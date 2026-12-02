import 'package:dart_frog/dart_frog.dart';
import 'package:sns_server/application/dto/api_error.dart';
import 'package:sns_server/application/services/auth_service.dart';
import 'package:sns_server/application/services/game_service.dart';

Future<Response> onRequest(RequestContext context, String gameId) async {
  if (context.request.method != HttpMethod.post) {
    return Response(statusCode: 405);
  }
  try {
    final body = await context.request.json();
    if (body case {'emojiId': final String id}) {
      final service = context.read<GameService>();
      final user = context.read<AuthenticatedUser>();
      await service.ensureGameLoaded(gameId);
      service.sendEmoji(
        gameId,
        user.id.toString(),
        id,
        displayName: user.displayName,
      );
      return Response.json(body: {'success': true});
    }
    throw const FormatException('Expected emojiId');
  } on FormatException catch (error) {
    return Response.json(statusCode: 400, body: apiError(error));
    // ignore: avoid_catching_errors
  } on StateError catch (error) {
    final status = switch (error.message) {
      'emojiRateLimited' => 429,
      'emojiPlayerRequired' => 403,
      'gameRecoveryFailed' => 503,
      _ when error.message.startsWith('Unknown') => 404,
      _ => 409,
    };
    return Response.json(statusCode: status, body: apiError(error));
  }
}
