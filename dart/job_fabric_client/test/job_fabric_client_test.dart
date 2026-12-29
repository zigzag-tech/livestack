import 'package:job_fabric_client/job_fabric_client.dart';
import 'package:test/test.dart';

void main() {
  test('submit times out (JobFabricException) when the gateway is unreachable',
      () async {
    // Port 1 is unconnectable; the submit must reject via the timeout path.
    final client = JobFabricClient(
      gatewayUrl: 'http://127.0.0.1:1',
      authToken: 't',
      defaultTimeout: const Duration(milliseconds: 300),
    );
    await expectLater(
      client.submit('echo', <String, dynamic>{'msg': 'x'}),
      throwsA(isA<JobFabricException>()),
    );
    await client.close();
  });

  test('close rejects in-flight waiters', () async {
    final client = JobFabricClient(
      gatewayUrl: 'http://127.0.0.1:1',
      authToken: 't',
      defaultTimeout: const Duration(seconds: 30),
    );
    final pending = client.submit('echo', <String, dynamic>{});
    // Attach the expectation BEFORE close() completes the error, so the
    // rejection has a listener (avoids an unhandled async error).
    final expectation =
        expectLater(pending, throwsA(isA<JobFabricException>()));
    await client.close();
    await expectation;
  });
}
