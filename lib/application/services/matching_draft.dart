part of 'room_service.dart';

enum MatchingSwapDecision { accept, decline, cancel }

extension MatchingDraft on RoomService {
  List<String> _matchingPickers(Room room) {
    final teams = [
      for (final teamId in ['1', '2'])
        room.players.where((player) => player.teamId == teamId).toList(),
    ];
    final offsets = [0, 0];
    var team = 0;
    var size = 1;
    while (offsets[0] < teams[0].length || offsets[1] < teams[1].length) {
      final block = teams[team].skip(offsets[team]).take(size).toList();
      final pending = [
        for (final player in block)
          if (player.characterDefinitionId == null) player.id,
      ];
      if (pending.isNotEmpty) return pending;
      offsets[team] += block.length;
      team = 1 - team;
      size = 2;
    }
    return const [];
  }

  Future<RoomResponse> setMatchingReady(
    String key,
    String playerId, {
    required String characterId,
    required bool ready,
  }) => _updateMatchingReview(key, playerId, (room) {
    final player = room.players.singleWhere((p) => p.id == playerId);
    if (player.characterDefinitionId != characterId) {
      throw StateError('matchCharacterChanged');
    }
    if (room.status != RoomStatus.confirming) {
      if (ready &&
          room.confirmedPlayers.contains(playerId) &&
          const {
            RoomStatus.ready,
            RoomStatus.starting,
            RoomStatus.inGame,
          }.contains(room.status)) {
        return false;
      }
      throw StateError('matchReviewRequired');
    }
    if (ready &&
        room.swapRequests.any((request) => request.involves(playerId))) {
      throw StateError('matchSwapPending');
    }
    return ready
        ? room.confirmedPlayers.add(playerId)
        : room.confirmedPlayers.remove(playerId);
  });

  Future<RoomResponse> requestMatchingSwap(
    String key,
    String playerId,
    String targetPlayerId,
  ) => _updateMatchingReview(key, playerId, (room) {
    if (room.status != RoomStatus.confirming) {
      throw StateError('matchReviewRequired');
    }
    final player = room.players.singleWhere((p) => p.id == playerId);
    final target = room.players
        .where((p) => p.id == targetPlayerId)
        .firstOrNull;
    if (target == null ||
        target.id == playerId ||
        target.teamId != player.teamId) {
      throw StateError('matchSwapTeammateRequired');
    }
    if (room.swapRequests.any(
      (request) =>
          request.fromPlayerId == playerId &&
          request.toPlayerId == targetPlayerId,
    )) {
      return false;
    }
    if (room.swapRequests.any(
      (request) =>
          request.involves(playerId) || request.involves(targetPlayerId),
    )) {
      throw StateError('matchSwapPending');
    }
    room.swapRequests.add(
      CharacterSwapRequest('${room.version + 1}', playerId, targetPlayerId),
    );
    return true;
  });

  Future<RoomResponse> resolveMatchingSwap(
    String key,
    String playerId,
    String requestId,
    MatchingSwapDecision decision,
  ) => _updateMatchingReview(key, playerId, (room) {
    final request = room.swapRequests
        .where((r) => r.id == requestId)
        .firstOrNull;
    if (request == null) return false;
    if (room.status != RoomStatus.confirming) {
      throw StateError('matchReviewRequired');
    }
    final authorizedId = decision == MatchingSwapDecision.cancel
        ? request.fromPlayerId
        : request.toPlayerId;
    if (playerId != authorizedId) throw StateError('matchSwapNotAuthorized');
    if (decision == MatchingSwapDecision.accept) {
      final from = room.players.indexWhere((p) => p.id == request.fromPlayerId);
      final to = room.players.indexWhere((p) => p.id == request.toPlayerId);
      final sender = room.players[from];
      final recipient = room.players[to];
      room.players[from] = RoomPlayer(
        id: sender.id,
        name: sender.name,
        teamId: sender.teamId,
        characterDefinitionId: recipient.characterDefinitionId,
      );
      room.players[to] = RoomPlayer(
        id: recipient.id,
        name: recipient.name,
        teamId: recipient.teamId,
        characterDefinitionId: sender.characterDefinitionId,
      );
      room.confirmedPlayers.removeAll([sender.id, recipient.id]);
    }
    room.swapRequests.remove(request);
    return true;
  });

  Future<RoomResponse> _updateMatchingReview(
    String key,
    String playerId,
    bool Function(Room) update,
  ) {
    final id = _get(key).id;
    return _serialize(id, () async {
      final current = _get(id);
      _requirePlayer(current, playerId);
      if (!current.matching) throw StateError('matchModeRequired');
      final room = roomFromJson(roomToJson(current));
      if (!update(room)) return _response(current);
      if (room.swapRequests.isEmpty &&
          room.players.every((p) => room.confirmedPlayers.contains(p.id))) {
        room.status = RoomStatus.ready;
      }
      room.version++;
      await _repo.save(room);
      _commitRoom(room);
      return _response(room);
    });
  }
}
