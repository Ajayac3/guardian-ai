import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:guardian_app/account_api.dart';
import 'package:guardian_app/onboarding_screen.dart';
import 'package:guardian_app/providers.dart';
import 'package:guardian_core/guardian_core.dart';
import 'package:guardian_services/guardian_services.dart';
import 'package:guardian_shared/guardian_shared.dart';

class _FakeAccountApi implements AccountApi {
  String? attestedRegion;

  @override
  Future<bool> isOnboarded() async => false;

  @override
  Future<void> attestAntiStalking({String? regionCode}) async {
    attestedRegion = regionCode;
  }

  @override
  Future<List<EmergencyContact>> listContacts() async => const [];

  @override
  Future<String> addContact({
    required String name,
    String? email,
    String? phone,
    String? relationship,
  }) async => 'c1';

  @override
  Future<void> revokeContact(String id) async {}

  @override
  Future<void> sendOtp(String contactId) async {}

  @override
  Future<void> verifyOtp(String contactId, String code) async {}

  @override
  Future<void> setRegion(String code) async {}

  @override
  Future<Map<String, dynamic>> exportData() async => const {};

  @override
  Future<void> deleteAccount() async {}
}

class _RecordingSession implements SessionService {
  final List<String> calls = [];

  @override
  Future<({EmergencySession session, SessionToken token})> create({
    required SessionKind kind,
    required ContactRef contact,
  }) async {
    calls.add('create');
    return (
      session: EmergencySession(
        id: 's1',
        kind: kind,
        status: SessionStatus.starting,
        startedAt: DateTime.utc(2026),
      ),
      token: const SessionToken(
        sessionId: 's1',
        livekitUrl: 'ws://x',
        room: 'r',
        publisherJwt: 'jwt',
        viewerUrl: 'http://v/?session=s1&t=tok',
      ),
    );
  }

  @override
  Stream<EmergencySession> watch(String sessionId) {
    calls.add('watch');
    return const Stream.empty();
  }

  @override
  Future<void> heartbeat(
    String sessionId, {
    GeoPing? location,
    int? batteryPct,
  }) async {
    calls.add('heartbeat');
  }

  @override
  Future<void> requestRecovery(String sessionId) async {
    calls.add('requestRecovery');
  }

  @override
  Future<void> cancelSoft(String sessionId) async {
    calls.add('cancelSoft');
  }
}

class _FakeStreaming implements StreamingService {
  int connectCalls = 0;
  int disconnectCalls = 0;

  @override
  Stream<PublishConnectionState> get connectionState => const Stream.empty();

  @override
  Future<void> connectPublisher(
    SessionToken token, {
    required bool audio,
    required bool video,
  }) async {
    connectCalls++;
  }

  @override
  Future<void> setAudioEnabled(bool enabled) async {}

  @override
  Future<void> setVideoEnabled(bool enabled) async {}

  @override
  Future<void> disconnect() async {
    disconnectCalls++;
  }
}

void main() {
  testWidgets(
    'OnboardingScreen shows all 4 spec §11 disclosures and gates Continue on both checkboxes',
    (tester) async {
      final api = _FakeAccountApi();
      var completed = false;

      await tester.pumpWidget(
        ProviderScope(
          child: MaterialApp(
            home: OnboardingScreen(
              api: api,
              onCompleted: () => completed = true,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Spec §11 required disclosures:
      expect(find.textContaining('complete device shutdown'), findsOneWidget);
      expect(
        find.textContaining('Platform restrictions vary by operating system'),
        findsOneWidget,
      );
      expect(
        find.textContaining('NOT an emergency-service dispatch'),
        findsOneWidget,
      );
      expect(
        find.textContaining('Recording laws vary by region'),
        findsOneWidget,
      );

      final checkboxes = find.byType(CheckboxListTile);
      expect(checkboxes, findsNWidgets(2));

      FilledButton continueButton() =>
          tester.widget<FilledButton>(find.byType(FilledButton));

      // Disabled initially.
      expect(continueButton().onPressed, isNull);

      // Checking only consent keeps Continue disabled.
      await tester.tap(checkboxes.at(0));
      await tester.pump();
      expect(continueButton().onPressed, isNull);

      // Checking only anti-stalking keeps Continue disabled.
      await tester.tap(checkboxes.at(0));
      await tester.tap(checkboxes.at(1));
      await tester.pump();
      expect(continueButton().onPressed, isNull);

      // Checking both enables Continue.
      await tester.tap(checkboxes.at(0));
      await tester.pump();
      expect(continueButton().onPressed, isNotNull);

      final buttonFinder = find.byType(FilledButton);
      await tester.ensureVisible(buttonFinder);
      await tester.pumpAndSettle();
      await tester.tap(buttonFinder);
      await tester.pumpAndSettle();
      expect(completed, isTrue);
      expect(api.attestedRegion, isNotNull);
    },
  );

  testWidgets('RecordingIndicator(active: true) has no dismiss controls', (
    tester,
  ) async {
    await tester.pumpWidget(
      const MaterialApp(home: Scaffold(body: RecordingIndicator(active: true))),
    );
    await tester.pump();

    final indicator = find.byType(RecordingIndicator);
    expect(indicator, findsOneWidget);
    expect(find.text('Recording — emergency session active'), findsOneWidget);

    expect(
      find.descendant(of: indicator, matching: find.byType(IconButton)),
      findsNothing,
    );
    expect(
      find.descendant(of: indicator, matching: find.byType(Dismissible)),
      findsNothing,
    );
    expect(
      find.descendant(of: indicator, matching: find.byType(GestureDetector)),
      findsNothing,
    );
    expect(
      find.descendant(of: indicator, matching: find.byType(TextButton)),
      findsNothing,
    );
  });

  test(
    'EmergencyController.stopLocalStream() disconnects streaming and makes zero SessionService calls',
    () async {
      final session = _RecordingSession();
      final streaming = _FakeStreaming();
      final container = ProviderContainer(
        overrides: [
          sessionServiceProvider.overrideWithValue(session),
          streamingServiceProvider.overrideWithValue(streaming),
          targetContactProvider.overrideWith(
            (_) async => const ContactRef(id: 'c1', name: 'Mum'),
          ),
        ],
      );
      addTearDown(container.dispose);

      final controller = container.read(emergencyControllerProvider.notifier);
      await controller.start(SessionKind.full);
      expect(
        container.read(emergencyControllerProvider).phase,
        EmergencyPhase.active,
      );
      expect(streaming.connectCalls, 1);

      session.calls.clear();
      await controller.stopLocalStream();

      expect(streaming.disconnectCalls, 1);
      expect(
        container.read(emergencyControllerProvider).phase,
        EmergencyPhase.idle,
      );
      expect(session.calls, isEmpty);
    },
  );
}
