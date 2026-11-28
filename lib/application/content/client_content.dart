import 'package:sns_kernel/sns_kernel.dart';
import 'package:sns_server/application/content/client_protocol.dart';

final class ClientTextResources {
  ClientTextResources({
    required this.presentation,
    required Map<String, Object?> logTemplates,
  }) : logTemplates = {
         'formatVersion': logTemplates['formatVersion'],
         'locale': logTemplates['locale'],
         'labels': logTemplates['labels'],
         'events': {
           ...logTemplates['events']! as Map<String, Object?>,
           ...?logTemplates['onlineEvents'] as Map<String, Object?>?,
         },
       };

  final Map<String, Object?> presentation;
  final Map<String, Object?> logTemplates;
}

/// The same validated executable definitions loaded by the running server.
/// Carries public definitions and text resources.
final class ClientContent {
  ClientContent(String source, {String? deckId, ClientTextResources? text})
    : json = {
        'protocol': clientProtocol,
        'contentSchemaVersion': clientContentSchemaVersion,
        'requiredFeatures': requiredClientFeatures,
        if (deckId != null) 'deckId': deckId,
        'content': clientExecutionContent(source),
        if (text != null) ...{
          'presentation': text.presentation,
          'logTemplates': text.logTemplates,
        },
      };
  final Map<String, Object?> json;
}
