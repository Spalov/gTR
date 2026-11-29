#include "translation.hpp"
#include "window.hpp"

#include <QApplication>
#include <QComboBox>
#include <QDir>
#include <QFile>
#include <QLabel>
#include <QLineEdit>
#include <QListView>
#include <QListWidget>
#include <QMessageBox>
#include <QPixmap>
#include <QPointer>
#include <QProcess>
#include <QPushButton>
#include <QScrollArea>
#include <QSettings>
#include <QStackedWidget>
#include <QTableWidget>
#include <QTemporaryDir>
#include <QTest>

#include <functional>
#include <iostream>
#include <memory>

namespace {
bool waitFor(const std::function<bool()> &predicate) {
    for (int attempt = 0; attempt < 800; ++attempt) {
        if (predicate())
            return true;
        QTest::qWait(10);
    }
    return false;
}

QJsonObject call(ServiceClient &service, const QString &method, const QJsonObject &params) {
    QJsonObject value;
    bool received = false;
    service.send(method, params, [&](const QJsonObject &data, const QString &error) {
        if (!error.isEmpty())
            std::cerr << method.toStdString() << ": " << error.toStdString() << '\n';
        value = data;
        received = true;
    });
    if (!waitFor([&] { return received; }))
        service.stop();
    return value;
}

void choose(QMessageBox::StandardButton choice, Qt::TextFormat *format = nullptr) {
    QTimer::singleShot(60, QCoreApplication::instance(), [choice, format] {
        if (auto *message = qobject_cast<QMessageBox *>(QApplication::activeModalWidget())) {
            if (format)
                *format = message->textFormat();
            if (auto *control = message->button(choice))
                control->click();
        }
    });
}

int fail(const char *reason) {
    std::cerr << reason << '\n';
    return 1;
}
}

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    app.setStyle("Fusion");
    app.setApplicationName("gTR-Test");
    app.setOrganizationName("gAssets-Tests");
    const auto args = app.arguments();
    if (args.size() != 5)
        return fail("Expected root, Python, resolution and scale");
    const auto root = QDir(args[1]).absolutePath();
    const auto python = QDir::cleanPath(QDir().absoluteFilePath(args[2]));
    const auto dimensions = args[3].split('x');
    if (dimensions.size() != 2)
        return fail("Expected resolution in the form WIDTHxHEIGHT");
    const int pixelsWide = dimensions.at(0).toInt();
    const int pixelsHigh = dimensions.at(1).toInt();
    const int scale = args[4].toInt();
    if (scale < 1 || pixelsWide < scale || pixelsHigh < scale)
        return fail("Resolution and scale must be positive integers");
    const int width = pixelsWide / scale;
    const int height = pixelsHigh / scale;
    Ukrainian translator;
    if (scale == 2)
        app.installTranslator(&translator);

    QTemporaryDir sandbox;
    if (!sandbox.isValid())
        return fail("Temporary directory required");
    const auto isolated = sandbox.path();
    qputenv("LOCALAPPDATA", isolated.toUtf8());
    qunsetenv("GTR_UPDATE_BOOT_FILE");
    QSettings::setDefaultFormat(QSettings::IniFormat);
    QSettings::setPath(QSettings::IniFormat, QSettings::UserScope, isolated);
    QSettings().setValue("language", scale == 2 ? "uk" : "ru");

    QFile source(sandbox.filePath("example.json"));
    if (!source.open(QIODevice::WriteOnly))
        return fail("Unable to write synthetic export");
    source.write(R"({"id":42,"name":"<b>Archive check</b>","type":"personal_chat","messages":[
        {"id":1,"type":"message","from":"Tester","from_id":"user1","date":"2026-01-01T10:00:00+02:00","text":"First"},
        {"id":2,"type":"message","from":"Tester","from_id":"user1","date":"2026-01-01T10:00:00+02:00","text":"Second","reply_to_message_id":1}
        ]})");
    source.close();
    ServiceClient client(root, python, &app);
    client.start();
    if (!waitFor([&] { return client.available(); }))
        return fail("Python protocol handshake did not complete");
    const auto value = call(client, "archive.analyze", {{"source", source.fileName()}});
    client.stop();
    const auto project = value["path"].toString();
    if (project.isEmpty())
        return fail("Python did not open the synthetic export");
    QProcess seedHistory;
    seedHistory.setWorkingDirectory(root);
    seedHistory.start(python, {"-X", "utf8", "-c", QString::fromUtf8(R"(
from pathlib import Path
import sys
from gtr.journal import Journal
registry = Journal(Path(sys.argv[1]), 'synthetic-ui')
with registry.connect(lock=True) as db:
    db.executemany('''INSERT INTO operations(id,created,peer,mode,fingerprint,scope,manifest_sha256,
        state,stage,messages,media,skipped,duplicates) VALUES (?,?,'synthetic-ui','owner','','','','VERIFYING',
        'verification',312,218,6,0)''', [(f'{i:032x}', '2026-11-28T08:30:00Z') for i in range(1, 105)])
)"), sandbox.filePath("gAssets/gTR/imports.sqlite")});
    if (!seedHistory.waitForFinished(8000) || seedHistory.exitStatus() != QProcess::NormalExit || seedHistory.exitCode() != 0)
        return fail("Could not create the synthetic operations journal");

    auto owner = std::make_unique<Window>(root, python, project);
    auto &window = *owner;
    window.resize(width, height);
    window.show();
    auto *nav = window.findChild<QListWidget *>("nav");
    auto *pages = window.findChild<QStackedWidget *>("pages");
    auto *records = window.findChild<QListView *>("archive-records");
    auto *query = window.findChild<QLineEdit *>("archive-query");
    auto *message = window.findChild<QLabel *>("archive-message");
    auto *reply = window.findChild<QPushButton *>("archive-reply");
    auto *history = window.findChild<QTableWidget *>("operation-history");
    auto *steps = window.findChild<QListWidget *>("steps");
    auto *next = window.findChild<QPushButton *>("wizard-next");
    auto *prepare = window.findChild<QPushButton *>("prepare-bundle");
    if (!nav || !pages || !records || !query || !message || !reply || !history || !steps || !next || !prepare)
        return fail("Native widgets are unavailable");
    if (!waitFor([&] { return records->model()->rowCount() == 3; }))
        return fail("Native viewer did not receive the expected two records and date divider");
    if (window.width() > width || window.height() > height)
        return fail("Window minimum exceeds the requested resolution and scale");
    if (records->model()->thread() != app.thread() || history->model()->thread() != app.thread())
        return fail("Archive or history model was created outside the GUI thread");
    nav->setCurrentRow(1);
    query->setText("Second");
    QMetaObject::invokeMethod(query, "returnPressed", Qt::DirectConnection);
    if (!waitFor([&] { return pages->isEnabled() && records->model()->rowCount() == 2; }))
        return fail("Synthetic reply was not isolated by filtering");
    records->setCurrentIndex(records->model()->index(1, 0));
    if (reply->isHidden() || !message->text().contains("Second"))
        return fail("Synthetic reply was not selected");
    reply->click();
    if (!waitFor([&] { return message->text().contains("First"); }) ||
        records->model()->rowCount() != 2 || !reply->isHidden())
        return fail("Reply lookup failed to open the exact off-page record");
    query->clear();
    QMetaObject::invokeMethod(query, "returnPressed", Qt::DirectConnection);
    if (!waitFor([&] { return pages->isEnabled() && records->model()->rowCount() == 3; }))
        return fail("Archive model did not return to the full selection");
    for (int index = 0; index < pages->count(); ++index) {
        nav->setCurrentRow(index);
        if (index == 3) {
            if (!waitFor([&] { return pages->isEnabled() && history->rowCount() == 100; }))
                return fail("Operation history did not load the bounded page");
            const auto expected = scale == 2 ? QString::fromUtf8("Очікує звіряння") : QString::fromUtf8("Ожидает сверки");
            if (!history->item(0, 1) || history->item(0, 1)->text() != expected)
                return fail("Verifying operations must be shown as awaiting verification");
        }
        QTest::qWait(40);
        const auto *scroll = qobject_cast<QScrollArea *>(pages->currentWidget());
        if (!scroll || scroll->widget()->width() > scroll->viewport()->width() + 1) {
            if (scroll)
                std::cerr << "Page " << index << ", content " << scroll->widget()->width()
                          << ", viewport " << scroll->viewport()->width() << '\n';
            return fail("Native page is clipped horizontally");
        }
        if (index == 1 && width == 1366 && scale == 1) {
            const auto screenshot = qEnvironmentVariable("GTR_NATIVE_TEST_SCREENSHOT");
            if (!screenshot.isEmpty() && !window.grab().save(screenshot, "PNG"))
                return fail("Unable to save the requested synthetic screenshot");
        }
    }
    if (!waitFor([&] { return pages->isEnabled(); }))
        return fail("UI did not finalize the storage task");
    nav->setCurrentRow(2);
    next->click();
    next->click();
    if (!waitFor([&] { return steps->currentRow() == 2 && next->isEnabled(); }))
        return fail("Native wizard did not analyze the selected chat");
    next->click();
    Qt::TextFormat consentFormat = Qt::AutoText;
    choose(QMessageBox::No, &consentFormat);
    prepare->click();
    const auto packages = sandbox.filePath("gAssets/gTR/packages");
    if (steps->currentRow() != 3 || QFileInfo::exists(packages))
        return fail("Declining the local package did not stop preparation");
    if (consentFormat != Qt::PlainText)
        return fail("Package confirmation interprets an archive title as markup");
    choose(QMessageBox::Yes);
    prepare->click();
    if (!waitFor([&] { return steps->currentRow() == 4; }))
        return fail("Native wizard did not finish the local package");
    if (QDir(packages).entryList(QDir::Dirs | QDir::NoDotAndDotDot).size() != 1)
        return fail("A single package should have been published");
    if (scale == 1) {
        nav->setCurrentRow(1);
        QMetaObject::invokeMethod(query, "returnPressed", Qt::DirectConnection);
    } else {
        nav->setCurrentRow(3);
    }
    if (pages->isEnabled())
        return fail("No active model request before window close");
    QPointer<QAbstractItemModel> model = records->model();
    QPointer<QAbstractItemModel> historyModel = history->model();
    window.close();
    owner.reset();
    QTest::qWait(50);
    if (!model.isNull() || !historyModel.isNull())
        return fail("A model survived destruction of its window");
}
