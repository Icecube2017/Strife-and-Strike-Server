import 'dart:io';

import 'package:dart_frog/dart_frog.dart';
import 'package:sns_server/application/content/wiki_presentation.dart';

Future<void> init(InternetAddress address, int port) async {
  await refreshWikiPresentation();
}

Future<HttpServer> run(Handler handler, InternetAddress address, int port) =>
    serve(handler, address, port);
