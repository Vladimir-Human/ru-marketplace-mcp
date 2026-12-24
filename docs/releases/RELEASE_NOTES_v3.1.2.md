# v3.1.2

- Восстановлены разрешённые CORS-запросы к локальному HTTP-серверу с FastMCP 4.2.10. Явный список разрешённых источников FastMCP сохраняется (#391).
- В обоих Docker-образах исправлен запуск драйвера Playwright. Подключение к удалённому браузеру больше не прерывается из-за отсутствия libatomic.so.1 (#390).

## English

- Restored allowed CORS requests to the local HTTP server with FastMCP 4.2.10 while preserving explicit FastMCP origin restrictions (#391).
- Both Docker images now include libatomic.so.1 so the Playwright driver can start when connecting to a remote browser (#390).
