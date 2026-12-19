# LlamaVoyage Mobile API Contract

Target client: separate Android repository (`llamavoyage-android`, Kotlin + Jetpack Compose + OkHttp CookieJar).

## Authentication (First-Party Session Cookie)

Use **username/password login** so the app receives a first-party `odysseus_session` cookie (not a delegated `ody_` Bearer token). Delegated tokens intentionally cannot approve tool calls (`_reject_delegated_tool_approval`), access autonomous execution modes, or act as admin.

- `POST /api/mobile/login` (public)
  - Request JSON: `{"username": "...", "password": "...", "totp_code": "", "remember": true, "device_label": "Android"}`
  - 2FA required: `200 {"ok": false, "requires_totp": true, "username": "..."}`
  - Success: `200` + `Set-Cookie: odysseus_session=...; HttpOnly; SameSite=Lax; Path=/`
    Body: `{"ok": true, "username": "...", "is_admin": true, "privileges": {...}, "version": "...", "default_model": "...", "session_cookie": "odysseus_session", "session_ttl": 604800, "capabilities": {...}}`
  - Errors: `400` missing fields, `401` invalid credentials/2FA, `429` rate limit (`15/min`).
- `POST /api/mobile/logout` (public, idempotent)
  - Revokes session cookie and clears it.
- `GET /api/mobile/me` (auth required)
  - Current user profile, `is_admin`, `privileges`, `version`, `default_model`, `capabilities`.
- `GET /api/mobile/bootstrap` (auth required)
  - Startup summary: `user`, `is_admin`, `version`, `signup_enabled`, `session_count`, `default_model`, `capabilities`.

## Data & In-App Notifications

- `GET /api/mobile/sessions?limit=30&archived=false`
- `GET /api/mobile/session/{session_id}/messages?limit=40`
- `GET /api/mobile/projects`
- `GET /api/mobile/notifications?limit=30&since=<iso>`
  - Returns `unread_count`, `last_read_at`, and `notifications[]` (`id`, `title`, `message`, `status`, `created_at`, `unread`).
- `POST /api/mobile/notifications/read`
  - Optional body: `{"through": "<iso>"}` (defaults to current UTC time).
  - Returns `{"ok": true, "last_read_at": "..."}`.

## Existing Core Endpoints (Reused Directly via Session Cookie)

- **Models:** `GET /api/models`
- **Sessions CRUD:**
  - `GET /api/sessions`
  - `POST /api/session`
  - `PATCH /api/session/{sid}`
  - `DELETE /api/session/{sid}`
  - `POST /api/session/{sid}/archive`
  - `POST /api/session/{sid}/unarchive`
- **Chat Streaming (SSE):**
  - `POST /api/chat_stream` (`multipart/form-data`)
    - Fields: `message`, `session`, `mode` (`chat` | `agent`), `attachments`, `use_web`, `allow_bash`, `allow_web_search`, `thinking_mode` (`on` | `off`), `reasoning_effort`, `plan_mode`
  - `POST /api/chat/stop/{session_id}`
  - `GET /api/chat/stream_status/{session_id}`
  - `GET /api/chat/resume/{session_id}`
- **Tool Approval (Interactive Session Required):**
  - Send `POST /api/chat_stream` (`multipart/form-data`) with:
    - `session`
    - `tool_approval_id`
    - `tool_approval_decision` (`approve`, `approve_task`, `deny`, etc.)
  - Stream emits `data: {"type": "tool_approval_resolved", "decision": "..."}` followed by turn continuation events.
- **Uploads:** `/api/upload` (images/files from camera, gallery, or Android Share Intent).
