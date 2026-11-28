import 'dart:convert';
import 'dart:io';

import 'package:sns_kernel/sns_kernel.dart';
import 'package:sns_server/application/content/client_content.dart';

/// Run from the server directory with the destination JSON file as the argument.
void main(List<String> args) {
  if (args.length != 1) {
    stderr.writeln('Usage: dart run bin/export_web_content.dart <output.json>');
    exitCode = 64;
    return;
  }
  final source = File(
    Platform.environment['GAME_CONTENT_PATH'] ?? 'content/content_items.json',
  ).readAsStringSync();
  final definitions = ExecutableContent.decode(
    source,
    deckId: Platform.environment['GAME_DECK_ID'],
  );
  Map<String, Object?> read(String path) =>
      jsonDecode(File(path).readAsStringSync()) as Map<String, Object?>;
  final content = ClientContent(
    source,
    deckId: definitions.selectedDeck.id,
    text: ClientTextResources(
      presentation: read('content/presentation_zh_CN.json'),
      logTemplates: read('content/logs_zh_CN.json'),
    ),
  );
  final output = File(args.single);
  output.parent.createSync(recursive: true);
  File('${output.path}.tmp')
    ..writeAsStringSync('${jsonEncode(content.json)}\n')
    ..renameSync(output.path);
  stdout.writeln('Exported ${definitions.catalog.version} to ${output.path}');
}
