# Guardian AI

Workspace: `app/`, `packages/{core,shared,services,services_*,features/*}`, `viewer/`, `supabase/`.
Checks: `python3 tool/check_invariants.py`, `dart analyze .`, `dart format --output none --set-exit-if-changed .`, `flutter test --no-pub`.

## Decisions & Caveats
- **Termination:** Server-authoritative only (`end_session_by_contact`, `pg_cron` timeout, service-role). `stopLocalStream()` drops local transport only; `cancelSoft()` is soft-alert-only.
- **ADR D3 swap seam:** Bind `services_*`/SDKs only in `app/lib/bootstrap.dart` (ratchet in `tool/check_invariants.py`).
- **ADR D4 relay:** Transport-encrypted trusted relay by default (Chromium E2EE optional).
- **ADR D6 viewer:** Account-less magic-token grants; 3s REST poll (local Realtime skips function-RLS `postgres_changes`). Connect media before map init.
- **ADR D7 maps:** OSM tiles (no paid key).
- **ADR D8 crypto/queue:** Pure-Dart `cryptography` HKDF + `FileOfflineQueue` (keeps `services_offline_drift` name).
- **Store compliance:** No iOS always-on wake-word (App Intents/Action Button/Control Center); non-dismissible indicator; `SEND_SMS` off.
- **Triggers:** `<300ms` latency target; VAD-gated.
- **Host (Podman/SELinux):** `DOCKER_HOST=unix:///run/user/1000/podman/podman.sock`; run `chcon -Rt container_file_t supabase` after Edge fn edits.
- **Caveats:** 4 M9 Swift files aren't wired in `project.pbxproj` (Mac/Xcode needed). Gap: `revoked_at`/`jti` aren't written on session end yet.
