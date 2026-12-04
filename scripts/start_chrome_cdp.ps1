# Start Chrome with CDP enabled, in a dedicated scraping profile by default.
# Required by the eight connectors that read through a browser: Ozon, Avito,
# Taobao, Megamarket, DNS, Citilink, AliExpress and Lamoda's search path.
#
# Run this BEFORE using those connectors' tools.
# Your everyday Chrome can stay open: this starts a separate Chrome with its
# own --user-data-dir, which Chrome allows next to another profile.
#
# === SECURITY THREAT MODEL ===
# CDP hands full control of the profile it attaches to - every session logged in
# there - to any process running as this user. Bound to 127.0.0.1 ONLY (--remote-debugging-address)
# but any process running as the operator can connect.
#
# Recommendations:
#   - DO NOT run on shared/coworking networks without netstat verification.
#   - DO NOT run while executing untrusted code on the same machine.
#   - A dedicated scraping profile is the DEFAULT here; the main profile needs an
#     explicit -AllowMainProfile. Log into marketplaces only in it, and banking or
#     email stay outside the blast radius. To place it yourself:
#       .\start_chrome_cdp.ps1 -Profile "$env:LOCALAPPDATA\Chrome-Scraping"
#
# The window starts on-screen so a human can log in. Pass -Hidden for the old
# off-screen launch (the connector's own autostart still uses that). -Visible is
# still accepted for older commands; it changes nothing, visible is the default.
# When -Port and CHROME_CDP_PORT are not explicitly set and port 9222 is held
# by another program, the launcher reuses a READY persisted port in
# <Profile>\.cdp-port.json or picks a free port in CHROME_CDP_PORT_RANGE
# (default 9223-9232) and saves it to <Profile>\.cdp-port.json.

param(
    [int]$Port = 9222,
    [Parameter(Mandatory=$false)][string]$Profile,
    [switch]$AllowMainProfile,
    [switch]$Visible,  # accepted for compatibility: the window is visible by default
    [switch]$Hidden
)

$portExplicit = $PSBoundParameters.ContainsKey('Port')
if (-not $portExplicit -and $env:CHROME_CDP_PORT) {
    $rawEnvPort = $env:CHROME_CDP_PORT.Trim()
    if ($rawEnvPort -and $rawEnvPort.ToLowerInvariant() -ne 'auto') {
        $parsedEnvPort = 0
        if ([int]::TryParse($rawEnvPort, [ref]$parsedEnvPort) -and $parsedEnvPort -ge 1 -and $parsedEnvPort -le 65535) {
            $Port = $parsedEnvPort
            $portExplicit = $true
        }
    }
}
$fallbackEnv = if ($null -ne $env:CHROME_CDP_PORT_FALLBACK) { $env:CHROME_CDP_PORT_FALLBACK.Trim().ToLowerInvariant() } else { '1' }
$fallbackEnabled = (-not $portExplicit) -and ($fallbackEnv -notin @('0', 'false', 'no', 'off'))
$usedFallback = $false

if (-not $Profile) {
    if ($AllowMainProfile) {
        $Profile = "$env:LOCALAPPDATA\Google\Chrome\User Data"
        Write-Warning "[!] Using MAIN Chrome profile - banking/email/GitHub sessions exposed!"
        Write-Warning "[!] CDP gives ANY local process full control of these sessions."
    } else {
        $Profile = "$env:LOCALAPPDATA\Chrome-Scraping"
        if (-not (Test-Path $Profile)) {
            New-Item -ItemType Directory -Force -Path $Profile | Out-Null
            Write-Host "[+] Created dedicated scraping profile: $Profile"
            Write-Host "[+] Chrome will start with an empty session - log into marketplaces only."
            Write-Host "[+] Banking/email session NOT present here = blast radius zero."
            Write-Host ""
        }
    }
}

# A trailing backslash (including on a drive root like D:\) would escape the
# closing quote of --user-data-dir below.
$Profile = $Profile.TrimEnd('\')

function Get-CdpVersion {
    param([int]$CheckPort = $Port)
    # A CDP endpoint answers /json/version with JSON naming Browser and
    # webSocketDebuggerUrl. Read and parse it with a 3-second timeout, the same
    # way in Windows PowerShell 5.1 and PowerShell 7.
    try {
        $request = [System.Net.WebRequest]::Create("http://127.0.0.1:$CheckPort/json/version")
        $request.Timeout = 3000
        $response = $request.GetResponse()
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        $body = $reader.ReadToEnd()
        $reader.Close()
        $response.Close()
        if (-not $body) { return $null }
        $info = $body | ConvertFrom-Json
        if ($info -and $info.Browser -and $info.webSocketDebuggerUrl) {
            return $info
        }
        return $null
    } catch {
        return $null
    }
}

function Test-LoopbackPortFree {
    param([int]$CheckPort)
    $sock = $null
    try {
        $sock = New-Object System.Net.Sockets.Socket(
            [System.Net.Sockets.AddressFamily]::InterNetwork,
            [System.Net.Sockets.SocketType]::Stream,
            [System.Net.Sockets.ProtocolType]::Tcp
        )
        $sock.ExclusiveAddressUse = $true
        $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Loopback, $CheckPort)
        $sock.Bind($ep)
        return $true
    } catch {
        return $false
    } finally {
        if ($null -ne $sock) { $sock.Dispose() }
    }
}

function Get-FallbackCandidatePorts {
    param([int]$ExcludePort)
    $candidates = @()
    $rawRange = if ($env:CHROME_CDP_PORT_RANGE) { $env:CHROME_CDP_PORT_RANGE.Trim() } else { '' }
    if ($rawRange) {
        $valid = $true
        foreach ($chunk in ($rawRange -split ',')) {
            $tok = $chunk.Trim()
            if (-not $tok) { $valid = $false; break }
            if ($tok -match '^(\d+)-(\d+)$') {
                $s = [int]$Matches[1]
                $e = [int]$Matches[2]
                if ($s -lt 1 -or $e -gt 65535 -or $s -gt $e -or ($e - $s + 1) -gt 64) { $valid = $false; break }
                for ($p = $s; $p -le $e; $p++) { $candidates += $p }
            } elseif ($tok -match '^\d+$') {
                $p = [int]$tok
                if ($p -lt 1 -or $p -gt 65535) { $valid = $false; break }
                $candidates += $p
            } else {
                $valid = $false; break
            }
            if ($candidates.Count -gt 64) { $valid = $false; break }
        }
        if (-not $valid) { $candidates = @() }
    }
    if ($candidates.Count -eq 0) {
        $candidates = 9223..9232
    }
    $ordered = @()
    foreach ($p in $candidates) {
        if ($p -ne $ExcludePort -and ($ordered -notcontains $p)) {
            $ordered += $p
        }
    }
    return $ordered
}

function Get-FreeFallbackPort {
    param([int]$ExcludePort)
    foreach ($cand in (Get-FallbackCandidatePorts -ExcludePort $ExcludePort)) {
        if (Test-LoopbackPortFree -CheckPort $cand) {
            return $cand
        }
    }
    $sock = $null
    try {
        $sock = New-Object System.Net.Sockets.Socket(
            [System.Net.Sockets.AddressFamily]::InterNetwork,
            [System.Net.Sockets.SocketType]::Stream,
            [System.Net.Sockets.ProtocolType]::Tcp
        )
        $sock.ExclusiveAddressUse = $true
        $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Loopback, 0)
        $sock.Bind($ep)
        return ([System.Net.IPEndPoint]$sock.LocalEndPoint).Port
    } catch {
        return $null
    } finally {
        if ($null -ne $sock) { $sock.Dispose() }
    }
}

function Read-PersistedCdpPort {
    param([string]$ProfileDir)
    $portFile = Join-Path $ProfileDir ".cdp-port.json"
    if (-not (Test-Path -LiteralPath $portFile -PathType Leaf)) { return $null }
    try {
        $item = Get-Item -LiteralPath $portFile -Force -ErrorAction Stop
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $null }
        if ($item.Length -le 0 -or $item.Length -gt 4096) { return $null }
        $data = (Get-Content -LiteralPath $portFile -Raw -Encoding UTF8) | ConvertFrom-Json
        if ($null -eq $data -or $null -eq $data.port) { return $null }
        if ($data.host -and ($data.host -notin @('127.0.0.1', 'localhost', '::1'))) { return $null }
        $p = [int]$data.port
        if ($p -ge 1 -and $p -le 65535) { return $p }
    } catch {
        return $null
    }
    return $null
}

function Write-PersistedCdpPort {
    param([string]$ProfileDir, [int]$ActivePort)
    $portFile = Join-Path $ProfileDir ".cdp-port.json"
    try {
        if (Test-Path -LiteralPath $portFile) {
            $item = Get-Item -LiteralPath $portFile -Force -ErrorAction Stop
            if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return }
        }
        $epoch = [Math]::Round(([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0), 3)
        $payload = (@{ version = 1; host = '127.0.0.1'; port = $ActivePort; updated_at = $epoch; pid = $null } | ConvertTo-Json -Compress) + "`n"
        $tmpFile = Join-Path $ProfileDir (".cdp-port." + $PID + "." + [Guid]::NewGuid().ToString("N") + ".tmp")
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tmpFile, $payload, $utf8NoBom)
        Move-Item -LiteralPath $tmpFile -Destination $portFile -Force
    } catch {
        return
    }
}

# 1. A CDP endpoint that already answers means the browser is up. Starting a
#    second Chrome for the same profile would only fail; say so and point at
#    the command that brings the window back.
if (Get-CdpVersion) {
    Write-Host "Chrome with CDP is already running on port $Port - nothing to start."
    Write-Host "To bring its window on-screen: marketplace-mcp browser show"
    exit 0
}

if ($fallbackEnabled) {
    $persistedPort = Read-PersistedCdpPort -ProfileDir $Profile
    if ($persistedPort -and ($persistedPort -ne $Port) -and (Get-CdpVersion -CheckPort $persistedPort)) {
        $Port = $persistedPort
        Write-Host "Chrome with CDP is already running on port $Port - nothing to start."
        Write-Host "To bring its window on-screen: marketplace-mcp browser show"
        exit 0
    }
}

if (-not (Test-LoopbackPortFree -CheckPort $Port)) {
    if ($fallbackEnabled) {
        $origPort = $Port
        $fallbackPort = Get-FreeFallbackPort -ExcludePort $origPort
        if (-not $fallbackPort) {
            Write-Error "Port $origPort is held by another program and no free fallback CDP port was found. Pass -Port <free port> or stop the other listener."
            exit 2
        }
        $Port = $fallbackPort
        $usedFallback = $true
        Write-Warning "[!] Port $origPort is held by another program; falling back to free CDP port $Port."
    } else {
        Write-Error "Port $Port is held by another program that does not answer as a CDP endpoint. Free the port or pass -Port <another port>."
        exit 2
    }
}

$chrome = $null
$browserCandidates = @()
if ($env:CHROME_BINARY) {
    $browserCandidates += $env:CHROME_BINARY
}
$browserCandidates += @(
    "${env:ProgramFiles}\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
)
if ($env:LOCALAPPDATA) {
    $browserCandidates += "${env:LOCALAPPDATA}\Google\Chrome\Application\chrome.exe"
}
$browserCandidates += @(
    "${env:ProgramFiles}\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
)
foreach ($candidate in $browserCandidates) {
    if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        $chrome = $candidate
        break
    }
}
if (-not $chrome) {
    Write-Error "Chrome or Edge not found (checked CHROME_BINARY, ProgramFiles, LOCALAPPDATA, and Microsoft Edge)"
    exit 1
}

# 2. A Chrome that already holds THIS profile would refuse to start a second
#    one with the same --user-data-dir. Other Chrome windows are fine.
$profileInUse = $false
try {
    # The whole switch, quoted or bare, anchored at its end: a sibling profile
    # such as "Chrome-Scraping-2" or "Shop Two" is not this one.
    $escapedProfile = [regex]::Escape($Profile)
    $profilePattern = '(?:--user-data-dir="' + $escapedProfile + '\\?"(?:\s|$)|--user-data-dir=' + $escapedProfile + '\\?(?:\s|$))'
    $running = Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='msedge.exe'" -ErrorAction Stop
    foreach ($proc in $running) {
        if ($proc.CommandLine -and $proc.CommandLine -match $profilePattern) {
            $profileInUse = $true
            break
        }
    }
} catch {
    Write-Warning "[!] Could not check whether the profile is in use; trying to start anyway."
}
# With -AllowMainProfile the profile is Chrome's own User Data: an everyday
# Chrome holds it without naming it on its command line, so any running
# Chrome counts as holding it.
if ($AllowMainProfile -and (Get-Process chrome -ErrorAction SilentlyContinue)) {
    $profileInUse = $true
}
if ($profileInUse) {
    Write-Error "Another Chrome is already using the profile $Profile. Close that window (or pass a different -Profile) and re-run."
    exit 2
}

Write-Host "Starting Chrome with CDP on port $Port (bound to 127.0.0.1)"
Write-Host "Profile: $Profile"
Write-Host ""
Write-Host "[!] CDP gives full Chrome session control to any local process."
Write-Host "    For dedicated scraping profile: pass -Profile <path>"
Write-Host ""
$chromeArgs = @(
    "--remote-debugging-port=$Port",
    "--remote-debugging-address=127.0.0.1",
    # Start-Process joins arguments with bare spaces, so a path with a space
    # ("User Data", a user name) would split in two without these quotes.
    "--user-data-dir=`"$Profile`"",
    "--no-first-run",
    "--no-default-browser-check"
)
if ($Hidden) {
    $chromeArgs += @(
        "--window-position=-32000,-32000",
        "--window-size=1280,720",
        "--start-minimized"
    )
}
# Anchor a tab so Chrome survives a connector closing its last page.
$chromeArgs += "about:blank"
$startParams = @{
    FilePath = $chrome
    ArgumentList = $chromeArgs
}
if ($Hidden) {
    $startParams.WindowStyle = "Hidden"
}
Start-Process @startParams
# Wait up to about 12 s for the endpoint, like the shell launcher; a port that
# never answers is a failure (exit 1), not a success with a warning.
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 400
    if (Get-CdpVersion) { $ready = $true; break }
}
if (-not $ready) {
    Write-Error "Chrome was launched but CDP did not bind within about 12 s. Check for another Chrome using $Profile, or try another -Port."
    exit 1
}
if ($usedFallback) {
    Write-PersistedCdpPort -ProfileDir $Profile -ActivePort $Port
} elseif ($Port -eq 9222) {
    $staleFile = Join-Path $Profile ".cdp-port.json"
    if (Test-Path -LiteralPath $staleFile -PathType Leaf) {
        try {
            $staleItem = Get-Item -LiteralPath $staleFile -ErrorAction Stop
            if (-not ($staleItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
                Remove-Item -LiteralPath $staleFile -Force -ErrorAction SilentlyContinue
            }
        } catch {
            # ignore
        }
    }
}
Write-Host "CDP ready on 127.0.0.1:$Port"
if ($usedFallback) {
    Write-Host "Saved active fallback port $Port in the scraping profile so marketplace-mcp finds it automatically."
}
if ($Hidden) {
    Write-Host "The window is off-screen. To log in or pass a site check: marketplace-mcp browser show"
}
