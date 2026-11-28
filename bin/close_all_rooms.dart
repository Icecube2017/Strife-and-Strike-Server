import 'dart:io';

import 'package:sns_server/infrastructure/db/db_connection.dart';
import 'package:sns_server/infrastructure/repo/room_expiry_store.dart';

Future<void> main(List<String> args) async {
  if (args.length != 1 || !File(args.single).existsSync()) {
    stderr.writeln('Pass the path to an existing server database.');
    exitCode = 1;
    return;
  }
  final db = await DbConnection.open(path: args.single);
  try {
    final result = SqliteRoomExpiryStore(db).closeAllOpenRooms();
    stdout.writeln(
      'Closed ${result.rooms} rooms. Removed ${result.unfinishedGames} unfinished games.',
    );
  } finally {
    await db.close();
  }
}
