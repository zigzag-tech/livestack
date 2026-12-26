// Integration smoke: submit a job to a live fabric gateway and print the result.
//   GATEWAY_URL=http://127.0.0.1:7799 TOKEN=t dart run bin/smoke.dart
// Start a gateway+worker first (see the package README / repo scripts).
import 'dart:io';

import 'package:job_fabric_client/job_fabric_client.dart';

Future<void> main() async {
  final url = Platform.environment['GATEWAY_URL'] ?? 'http://127.0.0.1:7799';
  final token = Platform.environment['TOKEN'];
  final client = JobFabricClient(
    gatewayUrl: url,
    authToken: token,
    defaultTimeout: const Duration(seconds: 10),
  );
  try {
    final result =
        await client.submit('echo', <String, dynamic>{'msg': 'hi-from-dart'});
    stdout.writeln('SMOKE PASS: echo result = $result');
  } catch (e) {
    stdout.writeln('SMOKE FAIL: $e');
    exitCode = 1;
  } finally {
    await client.close();
  }
}
