/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/

#pragma once

#include <QtCore/QFileInfo>
#include <QtCore/QProcess>
#include <QtCore/QStandardPaths>
#include <QtCore/QStringList>

namespace Core {

class LocalCamera final {
public:
	explicit LocalCamera(QObject *) {
		_reader.setStandardErrorFile(QProcess::nullDevice());
	}

	~LocalCamera() {
		stop();
	}

	[[nodiscard]] bool start() {
		stop();
		const auto helper = qEnvironmentVariable("TDESKTOP_LAB_CAMERA");
		const auto windows = !helper.isEmpty();
		const auto program = QStandardPaths::findExecutable(
			windows ? u"powershell.exe"_q : u"ffmpeg"_q);
		if (program.isEmpty()) return false;
		auto args = QStringList();
		if (windows) {
			args = { u"-NoLogo"_q, u"-NoProfile"_q, u"-NonInteractive"_q,
				u"-STA"_q, u"-WindowStyle"_q, u"Hidden"_q, u"-File"_q, helper };
		} else {
			if (!QFileInfo::exists(u"/dev/video0"_q)) return false;
			args = { u"-loglevel"_q, u"error"_q, u"-f"_q, u"v4l2"_q,
				u"-i"_q, u"/dev/video0"_q, u"-vf"_q,
				u"fps=10,scale=320:240:force_original_aspect_ratio=decrease"_q,
				u"-c:v"_q, u"mjpeg"_q, u"-q:v"_q, u"7"_q,
				u"-f"_q, u"image2pipe"_q, u"pipe:1"_q };
		}
		_windows = windows;
		_reader.start(program, args);
		return _reader.state() != QProcess::NotRunning;
	}

	void stop() {
		if (_reader.state() != QProcess::NotRunning) {
			_reader.write(_windows ? "stop\n" : "q\n");
			_reader.closeWriteChannel();
			if (!_reader.waitForFinished(500)) {
				_reader.kill();
				_reader.waitForFinished(400);
			}
		}
		if (_reader.isOpen()) _reader.close();
		_buffer.clear();
	}

	[[nodiscard]] bool failed() const {
		return _reader.state() == QProcess::NotRunning;
	}

	[[nodiscard]] QByteArray capture() {
		if (failed()) return {};
		_buffer += _reader.readAllStandardOutput();
		auto frame = QByteArray();
		while (true) {
			const auto start = _buffer.indexOf("\xff\xd8");
			if (start < 0) break;
			const auto end = _buffer.indexOf("\xff\xd9", start + 2);
			if (end < 0) break;
			if (end - start + 2 <= 65536) frame = _buffer.mid(start, end - start + 2);
			_buffer.remove(0, end + 2);
		}
		if (_buffer.size() > 131072) _buffer.clear();
		return frame;
	}

private:
	QProcess _reader;
	QByteArray _buffer;
	bool _windows = false;
};

} // namespace Core
