/// Pure-Dart client for the compute job fabric (socket.io) — the Dart
/// counterpart to jingway `adapters/jobfabric` (client.ts).
///
/// Submit a named job to a fabric gateway and await its result, optionally
/// streaming progress. Wire protocol mirrors the jingway adapter:
/// `job.submit` (with ack) -> `job.progress` / `job.result` / `job.error`,
/// keyed by a client-generated `jobId`.
library;

import 'dart:async';
import 'dart:math';

import 'package:socket_io_client/socket_io_client.dart' as io;

/// Protocol version the gateway expects in every submit.
const int jobFabricProtocolVersion = 1;

/// socket.io event names (must match jingway adapters/jobfabric/protocol.ts).
class JobFabricEvents {
  static const String submit = 'job.submit';
  static const String progress = 'job.progress';
  static const String result = 'job.result';
  static const String error = 'job.error';
}

/// Thrown when a job is rejected, fails on the worker, or times out.
class JobFabricException implements Exception {
  JobFabricException(this.message);
  final String message;
  @override
  String toString() => 'JobFabricException: $message';
}

class _Waiter {
  _Waiter(this.onProgress);
  final Completer<Object?> completer = Completer<Object?>();
  final void Function(Object? progress)? onProgress;
  Timer? timer;
}

/// A reusable client to a fabric gateway. Connects lazily on first [submit].
class JobFabricClient {
  JobFabricClient({
    required this.gatewayUrl,
    this.authToken,
    this.defaultTimeout = const Duration(seconds: 120),
  });

  final String gatewayUrl;
  final String? authToken;
  final Duration defaultTimeout;

  io.Socket? _socket;
  final Map<String, _Waiter> _waiters = <String, _Waiter>{};
  int _counter = 0;
  final Random _rng = Random();

  io.Socket _ensureSocket() {
    final existing = _socket;
    if (existing != null) return existing;

    final builder = io.OptionBuilder()
        .setTransports(<String>['websocket']).disableAutoConnect();
    if (authToken != null) {
      builder.setAuth(<String, dynamic>{'token': authToken});
    }
    final socket = io.io(gatewayUrl, builder.build());

    socket.on(JobFabricEvents.result, (dynamic data) {
      final map = _asMap(data);
      if (map != null) _settle(map['jobId'] as String, map['result'], null);
    });
    socket.on(JobFabricEvents.error, (dynamic data) {
      final map = _asMap(data);
      if (map != null) {
        _settle(map['jobId'] as String, null,
            JobFabricException(map['message']?.toString() ?? 'unknown error'));
      }
    });
    socket.on(JobFabricEvents.progress, (dynamic data) {
      final map = _asMap(data);
      if (map != null) {
        _waiters[map['jobId'] as String]?.onProgress?.call(map['progress']);
      }
    });

    socket.connect();
    _socket = socket;
    return socket;
  }

  static Map<String, dynamic>? _asMap(dynamic data) {
    if (data is Map) return data.cast<String, dynamic>();
    return null;
  }

  void _settle(String jobId, Object? result, Object? err) {
    final waiter = _waiters.remove(jobId);
    if (waiter == null) return;
    waiter.timer?.cancel();
    if (waiter.completer.isCompleted) return;
    if (err != null) {
      waiter.completer.completeError(err);
    } else {
      waiter.completer.complete(result);
    }
  }

  String _newJobId() =>
      '${DateTime.now().microsecondsSinceEpoch}-${_counter++}-${_rng.nextInt(1 << 31)}';

  /// Submit [input] to job [name]; resolves with the job's result (which may be
  /// `null`), or throws [JobFabricException] on rejection/failure/timeout.
  /// [onProgress] receives `job.progress` payloads for this job.
  Future<Object?> submit(
    String name,
    Object? input, {
    Duration? timeout,
    void Function(Object? progress)? onProgress,
  }) {
    final socket = _ensureSocket();
    final jobId = _newJobId();
    final limit = timeout ?? defaultTimeout;
    final waiter = _Waiter(onProgress);
    _waiters[jobId] = waiter;
    waiter.timer = Timer(limit, () {
      _waiters.remove(jobId);
      if (!waiter.completer.isCompleted) {
        waiter.completer.completeError(
          JobFabricException(
              'job $name ($jobId) timed out after ${limit.inMilliseconds}ms'),
        );
      }
    });

    socket.emitWithAck(
      JobFabricEvents.submit,
      <String, dynamic>{
        'jobId': jobId,
        'name': name,
        'input': input,
        'protocolVersion': jobFabricProtocolVersion,
      },
      ack: (dynamic resp) {
        final accepted = resp is Map && resp['accepted'] == true;
        if (!accepted) {
          final reason = resp is Map
              ? (resp['reason']?.toString() ?? 'unknown')
              : 'no ack';
          _settle(
              jobId, null, JobFabricException('job $name rejected: $reason'));
        }
      },
    );

    return waiter.completer.future;
  }

  /// Cancel all in-flight waiters and tear down the socket.
  Future<void> close() async {
    for (final waiter in _waiters.values) {
      waiter.timer?.cancel();
      if (!waiter.completer.isCompleted) {
        waiter.completer.completeError(JobFabricException('client closed'));
      }
    }
    _waiters.clear();
    _socket?.dispose();
    _socket = null;
  }
}
