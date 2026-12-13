#!/usr/bin/env python3
"""Unit tests for tool/check_invariants.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOL_DIR.parent
SCRIPT = TOOL_DIR / 'check_invariants.py'

sys.path.insert(0, str(TOOL_DIR))
import check_invariants  # noqa: E402

VALID_MANIFEST = """\
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
  <!-- <uses-permission android:name="android.permission.SEND_SMS"/> -->
  <uses-permission android:name="android.permission.FOREGROUND_SERVICE_MICROPHONE"/>
  <uses-permission android:name="android.permission.FOREGROUND_SERVICE_CAMERA"/>
  <uses-permission android:name="android.permission.FOREGROUND_SERVICE_LOCATION"/>
  <application android:label="guardian_app">
    <service
      android:name="com.example.ForegroundService"
      android:foregroundServiceType="microphone|camera|location"
      android:exported="false" />
  </application>
</manifest>
"""


def write_text(base: Path, rel: str, content: str) -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    return path


def make_clean_fixture(base: Path) -> None:
    write_text(
        base,
        'pubspec.yaml',
        'name: guardian_workspace\nenvironment:\n  sdk: ^3.11.3\n',
    )
    write_text(
        base,
        'packages/services/pubspec.yaml',
        'name: guardian_services\ndependencies:\n  meta: ^1.15.0\n',
    )
    write_text(
        base,
        'packages/services/lib/session_service.dart',
        (
            'abstract interface class SessionService {\n'
            '  // Deliberately exposes no end() / endSession().\n'
            '  Future<void> cancelSoft(String sessionId);\n'
            '}\n'
        ),
    )
    write_text(
        base,
        'packages/features/trigger/pubspec.yaml',
        'name: guardian_trigger\ndependencies:\n  guardian_services: ^0.1.0\n',
    )
    write_text(
        base,
        'packages/features/trigger/lib/shake_trigger_service.dart',
        'class ShakeTriggerService implements TriggerService {}\n',
    )
    write_text(
        base,
        'app/lib/bootstrap.dart',
        "import 'package:guardian_services_supabase/guardian_services_supabase.dart';\n",
    )
    write_text(
        base,
        'app/lib/account_api.dart',
        "import 'package:supabase_flutter/supabase_flutter.dart';\n",
    )
    write_text(
        base,
        'app/lib/settings_screen.dart',
        "import 'package:supabase_flutter/supabase_flutter.dart';\n",
    )
    write_text(
        base,
        'app/android/app/src/main/AndroidManifest.xml',
        VALID_MANIFEST,
    )
    write_text(
        base,
        'supabase/functions/_shared/livekit.ts',
        (
            '// Uses jose instead of livekit-server-sdk.\n'
            "import { SignJWT } from 'https://deno.land/x/jose/index.ts';\n"
        ),
    )
    write_text(
        base,
        'supabase/migrations/001_init.sql',
        (
            'create table public.emergency_sessions (id uuid primary key);\n'
            'alter table public.emergency_sessions enable row level security;\n'
        ),
    )
    write_text(
        base,
        'app/ios/Runner/AppDelegate.swift',
        'class AppDelegate {}\n',
    )
    write_text(
        base,
        'app/ios/Runner.xcodeproj/project.pbxproj',
        '/* AppDelegate.swift */\n',
    )


class TestCheckInvariantsRepo(unittest.TestCase):
    def test_real_repo_passes_default(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn('PASSED', proc.stdout)
        # Default mode prints warnings for the 4 unwired M9 iOS Swift files.
        self.assertIn('WARN [ios_pbxproj_swift_wiring]', proc.stdout)

    def test_real_repo_strict_ios_flags_unwired_swift(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), '--strict-ios'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('GuardianTriggerBridge.swift', proc.stderr)


class TestCheckInvariantsSynthetic(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        make_clean_fixture(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *, strict_ios: bool = False) -> list[check_invariants.Finding]:
        errors, _, _ = check_invariants.run_all(self.root, strict_ios=strict_ios)
        return errors

    def test_clean_fixture_passes(self) -> None:
        self.assertEqual(self._run(strict_ios=True), [])

    def test_services_forbids_flutter_and_sdks(self) -> None:
        write_text(
            self.root,
            'packages/services/pubspec.yaml',
            'name: guardian_services\ndependencies:\n  http: ^1.2.0\n  firebase_messaging: ^15.0.0\n',
        )
        write_text(
            self.root,
            'packages/services/lib/bad.dart',
            "import 'package:flutter/foundation.dart';\n",
        )
        errors = self._run()
        self.assertEqual(len(errors), 3)
        self.assertTrue(all(e.check == 'services_pure_dart' for e in errors))

    def test_features_forbids_impl_and_backend_sdk(self) -> None:
        write_text(
            self.root,
            'packages/features/session/pubspec.yaml',
            'name: guardian_session\ndependencies:\n  guardian_services_supabase: ^0.1.0\n',
        )
        write_text(
            self.root,
            'packages/features/session/lib/bad.dart',
            "import 'package:livekit_client/livekit_client.dart';\n",
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(e.check == 'features_boundaries' for e in errors))

    def test_swap_seam_ratchet(self) -> None:
        write_text(
            self.root,
            'app/lib/new_screen.dart',
            "import 'package:supabase_flutter/supabase_flutter.dart';\n",
        )
        write_text(
            self.root,
            'app/lib/account_api.dart',
            (
                "import 'package:supabase_flutter/supabase_flutter.dart';\n"
                "import 'package:livekit_client/livekit_client.dart';\n"
            ),
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(e.check == 'swap_seam' for e in errors))

    def test_catches_session_service_end_session_method(self) -> None:
        write_text(
            self.root,
            'packages/services/lib/session_service.dart',
            (
                'abstract interface class SessionService {\n'
                '  Future<void> endSession(String sessionId);\n'
                '}\n'
            ),
        )
        write_text(
            self.root,
            'packages/services_supabase/lib/impl.dart',
            (
                'class SupabaseSessionService implements SessionService {\n'
                '  @override\n'
                '  Future<void> terminate(String id) async {}\n'
                '}\n'
            ),
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(
            all(e.check == 'server_authoritative_termination' for e in errors)
        )

    def test_catches_update_and_rpc_writing_ended(self) -> None:
        write_text(
            self.root,
            'packages/services_supabase/lib/impl.dart',
            (
                'class Repo {\n'
                '  Future<void> bad1(dynamic c) => c.update({"status": "ended"});\n'
                "  Future<void> bad2(dynamic c) => c.rpc<void>('x', params: {'s': SessionStatus.ended});\n"
                '}\n'
            ),
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(
            all(e.check == 'server_authoritative_termination' for e in errors)
        )

    def test_catches_banned_dependencies_without_matching_offline_drift_name(self) -> None:
        write_text(
            self.root,
            'packages/services_offline_drift/pubspec.yaml',
            (
                'name: guardian_services_offline_drift\n'
                'description: replaces drift and sqlcipher_flutter_libs\n'
                'dependencies:\n'
                '  sqlcipher_flutter_libs: ^0.6.0\n'
                '  drift: ^2.20.0\n'
            ),
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(e.check == 'banned_dependencies' for e in errors))

    def test_catches_livekit_server_sdk_in_edge_functions(self) -> None:
        write_text(
            self.root,
            'supabase/functions/create-session/index.ts',
            "import { AccessToken } from 'npm:livekit-server-sdk@2';\n",
        )
        errors = self._run()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].check, 'edge_functions_no_livekit_sdk')

    def test_catches_active_send_sms_and_bad_fgs_manifest(self) -> None:
        write_text(
            self.root,
            'app/android/app/src/main/AndroidManifest.xml',
            VALID_MANIFEST.replace(
                '<!-- <uses-permission android:name="android.permission.SEND_SMS"/> -->',
                '<uses-permission android:name="android.permission.SEND_SMS"/>',
            ).replace('android:exported="false"', 'android:exported="true"'),
        )
        errors = self._run()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(e.check == 'android_manifest' for e in errors))

    def test_catches_print_and_sensitive_logging(self) -> None:
        write_text(
            self.root,
            'app/lib/noisy.dart',
            (
                'void f(dynamic _log, dynamic key, String masterKey) {\n'
                "  // print('ignored comment');\n"
                "  final s = 'print(ignored string)';\n"
                "  print('boom');\n"
                "  _log.i('k=$masterKey');\n"
                "  debugPrint('b=${key.bytes}');\n"
                '}\n'
            ),
        )
        errors = self._run()
        checks = sorted(e.check for e in errors)
        self.assertEqual(checks, ['no_print', 'no_sensitive_logs', 'no_sensitive_logs'])

    def test_catches_trigger_service_missing_interface(self) -> None:
        write_text(
            self.root,
            'packages/features/trigger/lib/voice_trigger_service.dart',
            'class VoiceTriggerService {}\n',
        )
        errors = self._run()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].check, 'trigger_service_interface')

    def test_catches_sql_table_missing_rls(self) -> None:
        write_text(
            self.root,
            'supabase/migrations/002_extra.sql',
            'create table public.audit_log (id bigint primary key);\n',
        )
        errors = self._run()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].check, 'sql_rls')

    def test_catches_sync_stream_sub_self_cancel_leak(self) -> None:
        write_text(
            self.root,
            'app/lib/leaky_watcher.dart',
            (
                'class Watcher {\n'
                '  dynamic _sessionSub;\n'
                '  void watch(dynamic s) {\n'
                '    _sessionSub = s.listen((e) {\n'
                '      if (e.ended) {\n'
                '        _sessionSub?.cancel();\n'
                '      }\n'
                '    });\n'
                '  }\n'
                '}\n'
            ),
        )
        errors = self._run()
        self.assertEqual([e.check for e in errors], ['sync_stream_sub_leak'])

        # Adding a post-assignment cancel guard resolves the violation.
        write_text(
            self.root,
            'app/lib/leaky_watcher.dart',
            (
                'class Watcher {\n'
                '  dynamic _sessionSub;\n'
                '  void watch(dynamic s) {\n'
                '    var endedSync = false;\n'
                '    _sessionSub = s.listen((e) {\n'
                '      if (e.ended) {\n'
                '        endedSync = true;\n'
                '        _sessionSub?.cancel();\n'
                '      }\n'
                '    });\n'
                '    if (endedSync) {\n'
                '      _sessionSub?.cancel();\n'
                '      _sessionSub = null;\n'
                '    }\n'
                '  }\n'
                '}\n'
            ),
        )
        self.assertEqual(self._run(), [])

    def test_catches_non_exhaustive_trigger_kind_branching(self) -> None:
        write_text(
            self.root,
            'app/lib/new_trigger_handler.dart',
            (
                'int handle(dynamic e) {\n'
                '  if (e.kind == TriggerKind.softAlert) return 1;\n'
                '  return 2;\n'
                '}\n'
            ),
        )
        errors = self._run()
        self.assertEqual([e.check for e in errors], ['exhaustive_trigger_kind'])

    def test_cli_exits_one_on_violation(self) -> None:
        write_text(
            self.root,
            'packages/services/pubspec.yaml',
            'name: guardian_services\ndependencies:\n  sqlcipher_flutter_libs: ^0.6.0\n',
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), '--root', str(self.root)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('sqlcipher_flutter_libs', proc.stderr)


if __name__ == '__main__':
    unittest.main()
