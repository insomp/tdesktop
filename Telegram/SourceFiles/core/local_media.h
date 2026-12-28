/*
This file is part of Telegram Desktop.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#pragma once

#include <QtCore/QBuffer>
#include <QtCore/QByteArray>
#include <QtCore/QFile>
#include <QtCore/QFileInfo>
#include <QtCore/QLocale>
#include <QtCore/QPointer>
#include <QtCore/QSaveFile>
#include <QtCore/QSize>
#include <QtGui/QImage>
#include <QtGui/QImageReader>
#include <QtGui/QPainter>
#include <QtGui/QPalette>
#include <QtGui/QPixmap>
#include <QtGui/QScreen>
#include <QtWidgets/QCheckBox>
#include <QtWidgets/QDialog>
#include <QtWidgets/QDialogButtonBox>
#include <QtWidgets/QFileDialog>
#include <QtWidgets/QHBoxLayout>
#include <QtWidgets/QLabel>
#include <QtWidgets/QMessageBox>
#include <QtWidgets/QPushButton>
#include <QtWidgets/QScrollArea>
#include <QtWidgets/QStyle>
#include <QtWidgets/QVBoxLayout>

namespace Core::LocalMedia {
namespace details {

inline constexpr auto kMaxSide = 2048;
inline constexpr auto kMaxBytes = 512 * 1024;
inline constexpr auto kMaxBase64 = ((kMaxBytes + 2) / 3) * 4;
inline constexpr auto kMaxSourceBytes = 32 * 1024 * 1024;
inline constexpr auto kMaxSourcePixels = 32 * 1000 * 1000;
inline constexpr auto kBounds = QSize(kMaxSide, kMaxSide);

[[nodiscard]] inline QSize Fit(QSize size, QSize bounds) {
	return (size.width() <= bounds.width() && size.height() <= bounds.height())
		? size
		: size.scaled(bounds, Qt::KeepAspectRatio).expandedTo(QSize(1, 1));
}

[[nodiscard]] inline QImage Read(
		const QByteArray &bytes,
		QSize bounds,
		bool source) {
	const auto jpeg = bytes.startsWith("\xff\xd8\xff")
		&& bytes.endsWith("\xff\xd9");
	const auto png = bytes.startsWith("\x89PNG\r\n\x1a\n");
	if (!jpeg && !(source && png)) {
		return {};
	}
	auto buffer = QBuffer();
	buffer.setData(bytes);
	if (!buffer.open(QIODevice::ReadOnly)) {
		return {};
	}
	auto reader = QImageReader(&buffer, jpeg ? "jpeg" : "png");
	reader.setAutoDetectImageFormat(false);
	reader.setAutoTransform(true);
	const auto size = reader.size();
	const auto limit = source ? 16384 : kMaxSide;
	if (size.isEmpty()
		|| size.width() > limit
		|| size.height() > limit
		|| qint64(size.width()) * size.height() > kMaxSourcePixels) {
		return {};
	}
	const auto scaled = Fit(size, bounds);
	if (scaled != size) {
		reader.setScaledSize(scaled);
	}
	auto image = reader.read();
	if (image.isNull() || image.width() > kMaxSide || image.height() > kMaxSide) {
		return {};
	}
	const auto fit = Fit(image.size(), bounds);
	if (fit != image.size()) {
		return image.scaled(fit, Qt::IgnoreAspectRatio, Qt::SmoothTransformation);
	}
	return image;
}

[[nodiscard]] inline QByteArray Prepare(const QString &path) {
	auto file = QFile(path);
	if (!QFileInfo(file).isFile()
		|| !file.open(QIODevice::ReadOnly)
		|| file.size() <= 0
		|| file.size() > kMaxSourceBytes) {
		return {};
	}
	const auto bytes = file.read(kMaxSourceBytes + 1);
	if (bytes.size() > kMaxSourceBytes || file.error() != QFileDevice::NoError) {
		return {};
	}
	const auto original = Read(bytes, kBounds, true);
	if (original.isNull()) {
		return {};
	}
	// A fresh canvas strips metadata and flattens transparency onto white.
	auto photo = QImage(original.size(), QImage::Format_RGB32);
	if (photo.isNull()) {
		return {};
	}
	photo.fill(Qt::white);
	{
		auto painter = QPainter(&photo);
		painter.drawImage(photo.rect(), original);
	}
	for (auto side = qMax(photo.width(), photo.height()); side > 0; side = side * 3 / 4) {
		const auto size = Fit(photo.size(), QSize(side, side));
		const auto candidate = photo.scaled(
			size,
			Qt::IgnoreAspectRatio,
			Qt::SmoothTransformation);
		for (const auto quality : { 86, 72 }) {
			auto result = QByteArray();
			auto output = QBuffer(&result);
			if (!output.open(QIODevice::WriteOnly)
				|| !candidate.save(&output, "JPEG", quality)) {
				return {};
			}
			if (result.size() <= kMaxBytes) {
				return result;
			}
		}
	}
	return {};
}

[[nodiscard]] inline QByteArray Decode(const QByteArray &base64) {
	if (base64.isEmpty() || base64.size() > kMaxBase64) {
		return {};
	}
	const auto bytes = QByteArray::fromBase64(
		base64,
		QByteArray::AbortOnBase64DecodingErrors);
	return (bytes.size() <= kMaxBytes && bytes.toBase64() == base64)
		? bytes
		: QByteArray();
}

class Canvas final : public QWidget {
public:
	explicit Canvas(const QImage &image) : _image(image) {
		setAccessibleName(tr("Photo"));
		setBackgroundRole(QPalette::Dark);
	}

protected:
	void paintEvent(QPaintEvent *) override {
		const auto target = QStyle::alignedRect(
			layoutDirection(),
			Qt::AlignCenter,
			Fit(_image.size(), size()),
			rect());
		auto painter = QPainter(this);
		painter.setRenderHint(QPainter::SmoothPixmapTransform);
		painter.drawImage(target, _image);
	}

private:
	QImage _image;

};

inline void Save(QWidget *parent, const QByteArray &bytes) {
	const auto guard = QPointer<QWidget>(parent);
	const auto path = QFileDialog::getSaveFileName(
		parent,
		QObject::tr("Save photo"),
		QObject::tr("photo.jpg"),
		QObject::tr("JPEG images (*.jpg *.jpeg)"));
	if (path.isEmpty() || !guard) {
		return;
	}
	auto output = QSaveFile(path);
	if (!output.open(QIODevice::WriteOnly)
		|| output.write(bytes) != bytes.size()
		|| !output.commit()) {
		QMessageBox::warning(
			parent,
			QObject::tr("Save photo"),
			QObject::tr("Could not save this photo. Choose a writable folder."));
	}
}

inline bool Show(QWidget *parent, const QByteArray &bytes, bool preview) {
	const auto image = Read(bytes, kBounds, false);
	if (image.isNull()) {
		QMessageBox::warning(
			parent,
			QObject::tr("Photo"),
			preview
				? QObject::tr("Choose a valid JPEG or PNG up to 32 MiB and 32 megapixels.")
				: QObject::tr("This photo is damaged or exceeds the size limit."));
		return false;
	}
	const auto dialog = new QDialog(parent);
	dialog->setAttribute(Qt::WA_DeleteOnClose);
	dialog->setWindowTitle(preview
		? QObject::tr("Photo preview")
		: QObject::tr("Photo"));
	const auto layout = new QVBoxLayout(dialog);
	const auto area = new QScrollArea(dialog);
	area->setAlignment(Qt::AlignCenter);
	area->setFrameShape(QFrame::NoFrame);
	area->setBackgroundRole(QPalette::Dark);
	area->setWidgetResizable(true);
	const auto canvas = new Canvas(image);
	area->setWidget(canvas);
	layout->addWidget(area, 1);

	const auto row = new QHBoxLayout();
	layout->addLayout(row);
	const auto info = new QLabel(
		QObject::tr("%1 × %2  ·  %3")
			.arg(image.width())
			.arg(image.height())
			.arg(QLocale().formattedDataSize(bytes.size())),
		dialog);
	row->addWidget(info);
	row->addStretch();
	const auto fit = new QCheckBox(QObject::tr("Fit image"), dialog);
	fit->setChecked(true);
	row->addWidget(fit);
	QObject::connect(fit, &QCheckBox::toggled, dialog, [=](bool enabled) {
		area->setWidgetResizable(enabled);
		if (!enabled) {
			canvas->resize(image.size());
		}
	});

	const auto buttons = new QDialogButtonBox(dialog);
	layout->addWidget(buttons);
	if (preview) {
		buttons->addButton(QDialogButtonBox::Cancel);
		const auto attach = buttons->addButton(
			QObject::tr("Attach photo"),
			QDialogButtonBox::AcceptRole);
		attach->setDefault(true);
	} else {
		buttons->addButton(QDialogButtonBox::Close);
		const auto save = buttons->addButton(
			QObject::tr("Save As…"),
			QDialogButtonBox::ActionRole);
		QObject::connect(save, &QPushButton::clicked, dialog, [=] {
			Save(dialog, bytes);
		});
	}
	QObject::connect(
		buttons,
		&QDialogButtonBox::accepted,
		dialog,
		&QDialog::accept);
	QObject::connect(
		buttons,
		&QDialogButtonBox::rejected,
		dialog,
		&QDialog::reject);
	const auto available = dialog->screen()->availableGeometry().size();
	const auto limit = available * (preview ? 0.55 : 0.85);
	const auto extra = QSize(
		0,
		row->sizeHint().height() + buttons->sizeHint().height());
	dialog->resize((image.size() + extra).boundedTo(limit));
	return dialog->exec() == QDialog::Accepted;
}

} // namespace details

[[nodiscard]] inline QByteArray Choose(QWidget *parent) {
	const auto guard = QPointer<QWidget>(parent);
	const auto path = QFileDialog::getOpenFileName(
		parent,
		QObject::tr("Choose a photo"),
		QString(),
		QObject::tr("Images (*.jpg *.jpeg *.png *.JPG *.JPEG *.PNG)"));
	if (path.isEmpty() || (parent && !guard)) {
		return {};
	}
	const auto bytes = details::Prepare(path);
	return details::Show(parent, bytes, true)
		? bytes.toBase64()
		: QByteArray();
}

[[nodiscard]] inline QPixmap Thumbnail(
		const QByteArray &base64,
		int maxWidth,
		int maxHeight) {
	if (maxWidth <= 0 || maxHeight <= 0) {
		return {};
	}
	return QPixmap::fromImage(details::Read(
		details::Decode(base64),
		QSize(maxWidth, maxHeight).boundedTo(details::kBounds),
		false));
}

inline void View(QWidget *parent, const QByteArray &base64) {
	details::Show(parent, details::Decode(base64), false);
}

} // namespace Core::LocalMedia
