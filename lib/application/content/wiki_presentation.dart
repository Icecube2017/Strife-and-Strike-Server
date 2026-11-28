import 'dart:async';
import 'dart:convert';
import 'dart:io';

const _cachePath = 'data/wiki/presentation_zh_CN.json';
const _bundledPath = 'content/presentation_zh_CN.json';

Future<void> refreshWikiPresentation() async {
  try {
    final env = Platform.environment;
    if (!File('config/sync.local.json').existsSync() &&
        !(env.containsKey('API_BASE_URL') && env.containsKey('API_TOKEN'))) {
      return;
    }
    final process = await Process.start('python', [
      '-X',
      'utf8',
      'scripts/pull_wiki.py',
      '--startup',
      '--timeout',
      '5',
    ]);
    final output = process.stdout.drain<void>();
    final errors = const Utf8Decoder(
      allowMalformed: true,
    ).bind(process.stderr).join();
    final (code, error, _) = await (process.exitCode, errors, output).wait
        .timeout(
          const Duration(seconds: 8),
          onTimeout: () {
            process.kill();
            throw TimeoutException('Wiki startup download timed out');
          },
        );
    if (code == 0) {
      final revision = _readPresentation(_cachePath)['wikiRevision'];
      stdout.writeln('Wiki presentation loaded (revision $revision).');
    } else {
      final detail = error.trim();
      stderr.writeln(
        'Wiki startup download failed (exit $code).'
        '${detail.startsWith('错误：') ? ' $detail' : ''}',
      );
    }
  } on ProcessException {
    stderr.writeln('Wiki startup download requires Python on PATH.');
  } on TimeoutException {
    stderr.writeln('Wiki startup download timed out.');
  } on FileSystemException {
    stderr.writeln('Wiki startup download could not read the local cache.');
  } on FormatException {
    stderr.writeln('Wiki startup download could not read the local cache.');
  }
}

Map<String, Object?> loadWikiPresentation() {
  try {
    final cached = _readPresentation(_cachePath);
    if (cached['wikiRevision'] case final int revision when revision >= 0) {
      return cached;
    }
  } on FileSystemException {
    // There may be no successful download on this machine yet.
  } on FormatException {
    stderr.writeln('Wiki presentation cache is invalid. Using bundled text.');
  }
  return _readPresentation(_bundledPath);
}

Map<String, Object?> _readPresentation(String path) {
  final value = jsonDecode(File(path).readAsStringSync());
  if (value is! Map<String, Object?> ||
      value['formatVersion'] != 1 ||
      value['locale'] != 'zh-CN' ||
      value['data'] is! Map<String, Object?>) {
    throw const FormatException('Invalid Wiki presentation');
  }
  return value;
}
