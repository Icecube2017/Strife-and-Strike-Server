import 'package:dart_frog/dart_frog.dart';
import 'package:sns_server/application/dto/api_error.dart';
import 'package:sns_server/application/services/auth_service.dart';
import 'package:sns_server/application/services/game_service.dart';
import 'package:sns_server/application/services/room_service.dart';

Future<Response> onRequest(RequestContext context, String id) async {
  if (context.request.method != HttpMethod.post) {
    return Response(statusCode: 405);
  }
  try {
    final user = context.read<AuthenticatedUser>().id.toString();
    final body = await context.request.json();
    if (body is! Map<String, dynamic> || body.length != 2) {
      throw const FormatException('Invalid request body');
    }
    final games = context.read<GameService>();
    final action = body['action'];
    if (action == 'request') {
      final target = body['targetPlayerId'];
      if (target is! String) throw const FormatException('Invalid swap target');
      final view = await games.requestMatchingSwap(id, user, target);
      return Response.json(body: view.toJson(viewerId: user));
    }
    final decision = switch (action) {
      'accept' => MatchingSwapDecision.accept,
      'decline' => MatchingSwapDecision.decline,
      'cancel' => MatchingSwapDecision.cancel,
      _ => throw const FormatException('Invalid swap action'),
    };
    final requestId = body['requestId'];
    if (requestId is! String)
      throw const FormatException('Invalid swap request ID');
    final view = await games.resolveMatchingSwap(id, user, requestId, decision);
    return Response.json(body: view.toJson(viewerId: user));
  } on FormatException catch (e) {
    return Response.json(statusCode: 400, body: apiError(e));
    // Room validation uses StateError.
    // ignore: avoid_catching_errors
  } on StateError catch (e) {
    return Response.json(statusCode: 409, body: apiError(e));
  }
}
