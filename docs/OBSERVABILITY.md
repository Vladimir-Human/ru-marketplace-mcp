# Store diagnostics without user data

Start with a local preview. These commands do not contact stores or modify the profile:

```console
marketplace-mcp doctor --local --json
marketplace-mcp cleanup --dry-run
marketplace-mcp browser stop --dry-run
```

`browser stop` is a separate, explicit action. It requires proof of the managed launch, browser executable, process creation time, profile, active leases and local endpoint. It drains operations before closing and refuses ambiguous or unrelated browsers, including custom profiles that were never registered. Closing the MCP client alone does not stop the reusable browser.

`cleanup` previews by default. Narrow it with `--processes` or `--artifacts`. Only `--apply` can change candidates, and each must still match the preview. Saved evidence, non-empty user directories, the browser profile, settings, history and watchlists are not cleanup targets.

If a shutdown was interrupted, preview the artifacts before applying cleanup. A partial stop lock is recovered only if it is old, the corresponding managed launch can be verified and no operation is active. An unverified lock is kept, and the command reports why.

## Why a store stopped answering

The ordinary store check distinguishes drift from a temporary refusal. It can now compare the observed structure with reviewed field paths and types. It does not perform an extra request for the comparison. A missing capture cannot prove a live shape.

The offline catalog has listings for all 51 sources. It distinguishes 48 captured product cards from three schema-only cards. Some native checks stop at the listing. A successful listing is not proof that a card was fetched.

```console
marketplace-mcp baseline validate --catalog-only
marketplace-mcp baseline validate
marketplace-mcp baseline diff --source vkusvill
```

The first command works with packaged evidence. Replays and diffs require a checkout with its frozen development dependencies and jsdom. A reviewed change requires `baseline update --source NAME --reason parser-change --confirm DIGEST` with the digest of that exact diff, or `--reject` to discard the proposal. Do not approve a drift just because a website returned different data.

## Trace a single call

Tracing needs no external service. No sink is configured by default. To keep bounded diagnostic traces, set `MCP_TRACE_DIR` to a dedicated private local directory in the server environment. Optional limits: `MCP_TRACE_SAMPLE_RATE`, `MCP_TRACE_MAX_TRACES`, `MCP_TRACE_MAX_SPANS`. Use the opaque id from a `trace.complete` event on stderr:

```console
marketplace-mcp trace TRACE_ID
```

The trace shows stage order, durations, source names, controlled statuses and cache hit ages, never a query, URL, card, header or credential. The local doctor reports whether an export is configured; it does not contact a collector. Python hosts can supply an explicitly configured OpenTelemetry span exporter (including OTLP) through `mcp_core.trace_export.use_otel_exporter`. The host owns the exporter lifecycle, transport and timeout; the marketplace package neither installs the SDK nor selects a collector.

For direct streaming HTTP calls, timing covers the send up to response headers. Loops that own the response body can measure through close and identify individual retries. Do not infer retries from consecutive requests: a listing and a card may require separate reads. The conversion of a native response is timed separately from the request and validation.
