import 'dart:convert';
import 'dart:io';

import 'package:dart_frog/dart_frog.dart';

List<String> readWebOrigins(File file, {String? environmentValue}) {
  if (environmentValue != null) return environmentValue.split(',');
  if (!file.existsSync()) return const [];

  final config = jsonDecode(file.readAsStringSync());
  final origins = config is Map ? config['allowedOrigins'] : null;
  if (origins is! List || origins.any((origin) => origin is! String)) {
    throw FormatException(
      '${file.path}: allowedOrigins must be a list of URLs',
    );
  }
  return origins.cast<String>();
}

Middleware webCors(Iterable<String> configuredOrigins) {
  final origins = {
    for (final value in configuredOrigins)
      if (value.trim().isNotEmpty) value.trim(),
  };
  if (origins.isEmpty) return (handler) => handler;

  return (handler) => (context) async {
    final request = context.request;
    final origin = request.headers['origin'];
    final allowOrigin = origin != null && origins.contains(origin);
    if (request.method == HttpMethod.options &&
        origin != null &&
        request.headers.containsKey('access-control-request-method')) {
      return Response(
        statusCode: allowOrigin ? 204 : 403,
        headers: {
          'Vary': 'Origin',
          if (allowOrigin) ...{
            'Access-Control-Allow-Origin': origin,
            'Access-Control-Allow-Methods': 'GET, POST, PATCH, DELETE, OPTIONS',
            'Access-Control-Allow-Headers': 'Authorization, Content-Type',
            'Access-Control-Max-Age': '600',
          },
        },
      );
    }

    final response = await handler(context);
    // Dart Frog checks this exact response to continue routing to later mounts.
    if (identical(response, Router.routeNotFound)) return response;
    final vary = response.headers['vary'];
    return response.copyWith(
      headers: {
        'Vary': vary == null ? 'Origin' : '$vary, Origin',
        if (allowOrigin) 'Access-Control-Allow-Origin': origin,
      },
    );
  };
}
