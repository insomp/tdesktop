/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#include "scheme.h"
#include "mtproto/independent_backend.h"

#include <QtCore/QCoreApplication>
#include <QtCore/QFileInfo>
#include <QtCore/QProcess>

#include <cstdio>

namespace {

constexpr auto kAda = 101;
constexpr auto kBo = 202;
constexpr auto kTimeout = 10000;
constexpr auto kText = "Hello from Desktop";

[[nodiscard]] bool HasMessage(const MTPVector<MTPMessage> &items, int id) {
	return items.v.size() == 1
		&& items.v.front().type() == mtpc_message
		&& items.v.front().c_message().vid().v == id
		&& items.v.front().c_message().vmessage().v == kText;
}

[[nodiscard]] const char *CheckConversation(MTP::IndependentBackend &backend) {
	if (backend.call(303, MTPupdates_GetState())) {
		return "unexpected fixture identity accepted";
	}
	const auto filters = backend.call(kBo, MTPmessages_GetDialogFilters());
	const auto pinned = backend.call(kBo, MTPmessages_GetPinnedDialogs(
		MTP_int(0)));
	const auto before = backend.call(kBo, MTPupdates_GetState());
	if (!filters || !pinned || !before
		|| filters->data().vfilters().v.size() != 1
		|| !pinned->data().vdialogs().v.isEmpty()
		|| before->data().vunread_count().v != 0) {
		return "initial state, filters or pinned dialogs";
	}

	const auto send = MTPmessages_SendMessage(
		MTP_flags(0),
		MTP_inputPeerUser(MTP_long(kBo), MTP_long(90000000001ULL)),
		MTPInputReplyTo(),
		MTP_string(kText),
		MTP_long(8101),
		MTPReplyMarkup(),
		MTP_vector<MTPMessageEntity>(),
		MTP_int(0),
		MTP_int(0),
		MTP_inputPeerEmpty(),
		MTPInputQuickReplyShortcut(),
		MTP_long(0),
		MTP_long(0),
		MTPSuggestedPost(),
		MTPInputRichMessage());
	const auto first = backend.call(kAda, send);
	const auto retry = backend.call(kAda, send);
	if (!first || !retry
		|| first->type() != mtpc_updateShortSentMessage
		|| retry->type() != mtpc_updateShortSentMessage) {
		return "send acknowledgment";
	}
	const auto &sent = first->c_updateShortSentMessage();
	const auto id = sent.vid();
	if (id.v <= 0
		|| retry->c_updateShortSentMessage().vid().v != id.v
		|| retry->c_updateShortSentMessage().vpts().v != sent.vpts().v) {
		return "retry mapping";
	}

	const auto &start = before->data();
	const auto difference = backend.call(kBo, MTPupdates_GetDifference(
		MTP_flags(0),
		start.vpts(),
		MTPint(),
		MTPint(),
		start.vdate(),
		start.vqts(),
		MTPint()));
	if (!difference || difference->type() != mtpc_updates_difference
		|| !HasMessage(difference->c_updates_difference().vnew_messages(), id.v)) {
		return "offline delivery";
	}

	const auto flags = MTPmessages_GetDialogs::Flag::f_exclude_pinned
		| MTPmessages_GetDialogs::Flag::f_folder_id;
	const auto dialogs = backend.call(kBo, MTPmessages_GetDialogs(
		MTP_flags(flags),
		MTP_int(0),
		MTP_int(0),
		MTP_int(0),
		MTP_inputPeerEmpty(),
		MTP_int(20),
		MTP_long(0)));
	if (!dialogs || dialogs->type() != mtpc_messages_dialogs) {
		return "dialog list";
	}
	const auto &list = dialogs->c_messages_dialogs().vdialogs().v;
	if (list.size() != 1 || list.front().type() != mtpc_dialog
		|| list.front().c_dialog().vtop_message().v != id.v
		|| list.front().c_dialog().vunread_count().v != 1) {
		return "dialog preview and unread count";
	}

	const auto ada = MTP_inputPeerUser(
		MTP_long(kAda),
		MTP_long(90000000002ULL));
	const auto history = backend.call(kBo, MTPmessages_GetHistory(
		ada,
		MTP_int(0),
		MTP_int(0),
		MTP_int(0),
		MTP_int(20),
		MTP_int(0),
		MTP_int(0),
		MTP_long(0)));
	const auto lookup = backend.call(kBo, MTPmessages_GetMessages(
		MTP_vector<MTPInputMessage>(1, MTP_inputMessageID(id))));
	const auto matches = [&](const auto &result) {
		return result
			&& result->type() == mtpc_messages_messages
			&& HasMessage(result->c_messages_messages().vmessages(), id.v);
	};
	if (!matches(history) || !matches(lookup)) {
		return "history or lookup";
	}

	const auto read = backend.call(kBo, MTPmessages_ReadHistory(ada, id));
	const auto after = backend.call(kBo, MTPupdates_GetState());
	if (!read || read->data().vpts_count().v != 1
		|| !after || after->data().vunread_count().v != 0) {
		return "read state";
	}
	const auto receipt = backend.call(kAda, MTPupdates_GetDifference(
		MTP_flags(0),
		sent.vpts(),
		MTPint(),
		MTPint(),
		sent.vdate(),
		MTP_int(0),
		MTPint()));
	if (!receipt || receipt->type() != mtpc_updates_difference) {
		return "sender sync";
	}
	const auto &events = receipt->c_updates_difference().vother_updates().v;
	if (events.size() != 1
		|| events.front().type() != mtpc_updateReadHistoryOutbox
		|| events.front().c_updateReadHistoryOutbox().vmax_id().v != id.v) {
		return "sender read receipt";
	}
	return nullptr;
}

} // namespace

int main(int argc, char *argv[]) {
	const auto app = QCoreApplication(argc, argv);
	const auto args = app.arguments();
	if (args.size() != 3 || !QFileInfo(args[2]).isFile()) {
		std::fprintf(stderr,
			"Usage: test_independent_backend <python> <bridge.py>\n");
		return 2;
	}
	auto bridge = QProcess();
	bridge.setProcessChannelMode(QProcess::ForwardedErrorChannel);
	bridge.start(args[1], {
		QStringLiteral("-B"),
		QFileInfo(args[2]).absoluteFilePath(),
	});
	if (!bridge.waitForStarted(kTimeout)) {
		std::fprintf(stderr, "Could not start local backend.\n");
		return 2;
	}
	auto backend = MTP::IndependentBackend(bridge);
	const auto failure = CheckConversation(backend);
	bridge.closeWriteChannel();
	if (!bridge.waitForFinished(kTimeout)
		|| bridge.exitStatus() != QProcess::NormalExit
		|| bridge.exitCode() != 0) {
		std::fprintf(stderr, "Local backend did not exit cleanly.\n");
		return 2;
	}
	if (failure) {
		std::fprintf(stderr, "Failed at %s.\n", failure);
		return 1;
	}
	std::puts("PASS: dialogs, retry, delivery, history, lookup and read receipt.");
	return 0;
}
