"""Company evidence, mail preview and history, always rendered as plain text."""
import json
import re
import threading
from html import escape
from urllib.parse import urlsplit

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPlainTextEdit, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from sales_manager.storage import now
from sales_manager.core.contacts import email_purpose, is_contact_email, normalize_email, recipient_emails
from sales_manager.core.offer_fields import MAX_SUBJECT_LENGTH
from sales_manager.mail.service import contact_permission, offer_delivery_body, save_contact_permission, save_offer
from .theme import enable_row_hover, notice_tone


def label(text):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setWordWrap(True)
    return item


def open_site(url):
    parsed = urlsplit(url)
    if parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username:
        QDesktopServices.openUrl(QUrl(url))


def confirm(parent, title, text, action='Продолжить'):
    box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.button(QMessageBox.StandardButton.Yes).setText(action)
    box.button(QMessageBox.StandardButton.No).setText('Отмена')
    box.setDefaultButton(QMessageBox.StandardButton.No)
    return box.exec() == QMessageBox.StandardButton.Yes


class CountriesDialog(QDialog):
    def __init__(self, countries, selected, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Страны')
        self.setMinimumWidth(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        self.resize(380, 520)
        search = QLineEdit()
        search.setPlaceholderText('Найти страну')
        layout.addWidget(search)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        choices = QVBoxLayout(body)
        self.checks = []
        for name in countries:
            checkbox = QCheckBox(name)
            checkbox.setChecked(name in selected)
            choices.addWidget(checkbox)
            self.checks.append(checkbox)
        choices.addStretch()
        scroll.setWidget(body)
        layout.addWidget(scroll)
        def filter_countries(value):
            from sales_manager.research.geography import COUNTRY_NAMES
            terms = value.casefold().strip()
            for checkbox in self.checks:
                names = COUNTRY_NAMES.get(checkbox.text(), (checkbox.text(),))
                checkbox.setVisible(any(terms in name.casefold() for name in names))
        search.textChanged.connect(filter_countries)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Выбрать')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Отмена')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected(self):
        return [item.text() for item in self.checks if item.isChecked()]


class SourcesDialog(QDialog):
    def __init__(self, sources, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Источники спроса')
        self.resize(900, 600)
        self.setMinimumSize(740, 480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        heading = label('Источники и факты')
        heading.setObjectName('dialogTitle')
        layout.addWidget(heading)
        self.sources = sources
        self.table = QTableWidget(len(sources), 4)
        self.table.setObjectName('sourceEvidenceTable')
        self.table.setHorizontalHeaderLabels(['Издание', 'Дата', 'Факт', 'Ссылка'])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        enable_row_hover(self.table)
        header = self.table.horizontalHeader()
        for column in (0, 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(3, 180)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        for index, source in enumerate(sources):
            excerpt = source.get('excerpt') or source.get('fact') or source.get('text') or ''
            fact = source.get('fact') or excerpt
            values = [urlsplit(source['url']).hostname or source['url'],
                      str(source.get('published_at') or '')[:10] or '—', fact, source['url']]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                self.table.setItem(index, column, item)
            self.table.setRowHeight(index, max(50, self.fontMetrics().height() + 28))
        def show():
            index = self.table.currentRow()
            if 0 <= index < len(sources):
                source = sources[index]
                excerpt = source.get('excerpt') or source.get('fact') or source.get('text') or ''
                self.text.setPlainText(f"{source.get('title') or ''}\n{source['url']}\nДата: {source.get('published_at') or 'не указана'}\n\n{excerpt}")
        def open_selected():
            index = self.table.currentRow()
            if 0 <= index < len(sources):
                open_site(sources[index]['url'])
        self.table.itemSelectionChanged.connect(show)
        self.table.itemActivated.connect(lambda _: open_selected())
        layout.addWidget(self.table, 1)
        layout.addWidget(self.text, 1)
        row = QHBoxLayout()
        open_button = QPushButton('Открыть источник')
        open_button.setEnabled(bool(sources))
        open_button.clicked.connect(open_selected)
        close = QPushButton('Закрыть')
        close.clicked.connect(self.accept)
        row.addWidget(open_button)
        row.addStretch()
        row.addWidget(close)
        layout.addLayout(row)
        if sources:
            self.table.setCurrentCell(0, 0)
        else:
            self.text.setPlainText('Источников пока нет.')


class ManualContactDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Добавить контакт вручную')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        form = QFormLayout()
        self.kind = QComboBox()
        self.kind.addItem('Email', 'email')
        self.kind.addItem('Телефон', 'phone')
        self.value = QLineEdit()
        self.value.setPlaceholderText('Адрес email или номер телефона')
        self.source = QLineEdit()
        self.source.setPlaceholderText('https://страница-источник.example/')
        form.addRow('Тип контакта', self.kind)
        form.addRow('Контакт', self.value)
        form.addRow('Публичный источник', self.source)
        layout.addLayout(form)
        layout.addWidget(label('Контакт будет помечен как добавленный вручную. Разрешение на письмо задаётся отдельно.'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText('Добавить')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Отмена')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class CompanyDialog(QDialog):
    def __init__(self, store, product_id, company_id, parent=None, *, recipient=''):
        super().__init__(parent)
        self.store = store
        self.product_id = product_id
        self.company_id = company_id
        company = store.one('SELECT * FROM companies WHERE id=?', (company_id,))
        fit = store.one('SELECT * FROM company_fit WHERE product_id=? AND company_id=?', (product_id, company_id)) or {}
        self.setWindowTitle(company['name'])
        self.resize(660, 700)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        heading = label(company['name'])
        heading.setObjectName('dialogTitle')
        layout.addWidget(heading)
        if company['url']:
            site = QPushButton(company['url'])
            site.setObjectName('link')
            site.clicked.connect(lambda: open_site(company['url']))
            layout.addWidget(site)
        status_labels = {'FIT': 'Подходит', 'INSUFFICIENT_EVIDENCE': 'Нужна проверка', 'NOT_FIT': 'Не подходит'}
        details = [status_labels.get(fit.get('status'), 'Нужна проверка'),
                   fit.get('reason') or 'Добавьте сведения о деятельности компании.']
        try:
            profile = json.loads(fit.get('activity_profile') or '{}')
        except (TypeError, ValueError):
            profile = {}
        if isinstance(profile, dict):
            for activity in profile.get('activities', []):
                if isinstance(activity, dict):
                    details.append('Деятельность: ' + str(activity.get('label', '')))
                    if activity.get('quote'):
                        details.append('Факт: «' + str(activity['quote']) + '»')
        self._company_details = details
        self._contact_details_start = len(details)
        self._saved_details = '\n'.join(details)
        self.add_contact = QPushButton('Добавить контакт с источником')
        self.add_contact.clicked.connect(self.add_manual_contact)
        layout.addWidget(self.add_contact)
        text = QPlainTextEdit(self._saved_details)
        self._fit_text = text
        text.setReadOnly(True)
        text.setMinimumHeight(120)
        layout.addWidget(text, 1)
        decision_form = QFormLayout()
        self.fit_status = QComboBox()
        for status, title in status_labels.items():
            self.fit_status.addItem(title, status)
        self.fit_status.setCurrentIndex(max(0, self.fit_status.findData(fit.get('status', 'INSUFFICIENT_EVIDENCE'))))
        self.fit_reason = QLineEdit()
        self.fit_reason.setMaxLength(600)
        self.fit_reason.setPlaceholderText('Почему товар подходит компании или не подходит')
        if (fit.get('fit_key') or '').startswith('manual:'):
            self.fit_reason.setText(fit.get('reason', ''))
        self._saved_fit_status = self.fit_status.currentData()
        self._saved_fit_reason = self.fit_reason.text().strip()
        self.fit_save = QPushButton('Сохранить решение')
        self.fit_save.clicked.connect(self.save_fit)
        decision_row = QHBoxLayout()
        decision_row.addWidget(self.fit_status, 1)
        decision_row.addWidget(self.fit_save)
        decision_form.addRow('Применимость товара', decision_row)
        decision_form.addRow('Причина решения', self.fit_reason)
        layout.addLayout(decision_form)
        self.fit_notice = label('')
        self.fit_notice.hide()
        layout.addWidget(self.fit_notice)
        self.fit_assess = None
        if (fit.get('status') == 'INSUFFICIENT_EVIDENCE' and hasattr(parent, 'ai')
                and not (fit.get('fit_key') or '').startswith('manual:')):
            assess = QPushButton('Оценить применимость')
            self.fit_assess = assess
            def evaluate():
                latest = store.one('SELECT fit_key FROM company_fit WHERE product_id=? AND company_id=?', (product_id, company_id)) or {}
                if (latest.get('fit_key') or '').startswith('manual:'):
                    assess.setEnabled(False)
                    return
                if not parent.has_saved_credential('gigachat_key'):
                    parent.guide('Для оценки применимости введите ключ GigaChat в настройках и нажмите «Проверить».', settings=True)
                    self.reject()
                    return
                def done(result):
                    updated = store.one('SELECT status,reason FROM company_fit WHERE product_id=? AND company_id=?', (product_id, company_id)) or {}
                    self._show_fit(updated.get('status'), updated.get('reason', 'Оценка завершена.'))
                    if self._has_unsaved_fit():
                        self.fit_notice.setText('Ручная оценка осталась в полях. Нажмите «Сохранить решение», чтобы применить её.')
                        self.fit_notice.show()
                    elif updated.get('status') == 'NOT_FIT':
                        self.fit_notice.setText('Компания доступна в фильтре «Не подходят». При необходимости сохраните ручное решение.')
                        self.fit_notice.show()
                    parent.refresh_companies()
                def failed(message):
                    text.setPlainText(message + '\n\n' + self._saved_details)
                def finished():
                    if isValid(self):
                        for control in (self.fit_save, self.fit_status, self.fit_reason):
                            control.setEnabled(True)
                        current = store.one('SELECT status,fit_key FROM company_fit WHERE product_id=? AND company_id=?', (product_id, company_id)) or {}
                        assess.setEnabled(current.get('status') == 'INSUFFICIENT_EVIDENCE'
                                          and not (current.get('fit_key') or '').startswith('manual:'))
                worker = parent.submit(lambda emit: parent.ai.assess_fit(product_id, company_id, force=True), done,
                                       owner=self, failed=failed, finished=finished,
                                       busy_message='GigaChat оценивает применимость товара', company_id=company_id)
                if worker is None:
                    failed('Дождитесь окончания другой операции и повторите оценку.')
                    return
                for control in (assess, self.fit_save, self.fit_status, self.fit_reason):
                    control.setEnabled(False)
                text.setPlainText('GigaChat оценивает сохранённые факты…')
            assess.clicked.connect(evaluate)
            layout.addWidget(assess)
        row = QHBoxLayout()
        self._source_choice = QComboBox()
        self._source_button = QPushButton('Источник')
        self._source_button.clicked.connect(lambda: open_site(self._source_choice.currentData()))
        row.addWidget(self._source_choice, 1)
        row.addWidget(self._source_button)
        layout.addLayout(row)
        self._refresh_contact_details()
        layout.addWidget(label('Разрешение на контакт'))
        form = QFormLayout()
        self.email = QComboBox()
        self.email.addItems([row['email'] for row in recipient_emails(store, company_id)])
        selected = self.email.findText(recipient)
        if selected >= 0:
            self.email.setCurrentIndex(selected)
        self.basis = QLineEdit()
        self.basis.setPlaceholderText('Например: согласие получателя')
        self.evidence = QLineEdit()
        self.evidence.setPlaceholderText('Документ, ссылка или дата и способ получения')
        self.optout = QCheckBox('Не отправлять письма')
        form.addRow('Email', self.email)
        form.addRow('Основание', self.basis)
        form.addRow('Подтверждение', self.evidence)
        form.addRow('', self.optout)
        layout.addLayout(form)
        self.restore_contact = QPushButton('Снять запрет для выбранного email')
        self.restore_contact.clicked.connect(self.restore_permission)
        layout.addWidget(self.restore_contact)
        self.load_permission(self.email.currentText())
        self.email.currentIndexChanged.connect(self._permission_recipient_changed)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText('Сохранить разрешение')
        buttons.button(QDialogButtonBox.StandardButton.Close).setText('Закрыть')
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        self.permission_save = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.permission_save.setEnabled(self.email.count() > 0)
        layout.addWidget(buttons)

    def _refresh_contact_details(self):
        store, company_id = self.store, self.company_id
        fit = store.one('SELECT source_ids FROM company_fit WHERE product_id=? AND company_id=?',
                        (self.product_id, company_id)) or {}
        details = self._company_details[:self._contact_details_start]
        contacts = store.query('SELECT c.kind,c.value,c.checked_at,c.source_id,s.title AS source_title '
                               'FROM company_contacts c LEFT JOIN sources s ON s.id=c.source_id '
                               'WHERE c.company_id=? ORDER BY c.kind,c.id', (company_id,))
        contacts = [row for row in contacts if row['kind'] != 'email' or is_contact_email(row['value'])]
        details.append('\nКонтакты')
        details.extend(f"{row['value']} · {str(row['checked_at'] or '')[:10]}"
                       f" · {'добавлен вручную' if str(row.get('source_title') or '').startswith('Ручной источник') else 'источник не указан' if not row.get('source_id') else 'источник указан'}"
                       for row in contacts)
        if not contacts:
            details.append('Автоматически контакты не найдены. Проверьте сайт компании и добавьте контакт вручную.')
        try:
            ids = [int(value) for value in json.loads(fit.get('source_ids') or '[]')]
        except (ValueError, TypeError):
            ids = []
        ids.extend(row['source_id'] for row in store.query('SELECT source_id FROM company_contacts WHERE company_id=? AND source_id IS NOT NULL', (company_id,)))
        self.sources = []
        for source_id in dict.fromkeys(ids):
            source = store.one('SELECT * FROM sources WHERE id=?', (source_id,))
            if source:
                self.sources.append(source)
                details.append(f"\n{source['title']}\n{source['url']}\nПроверено: {source['fetched_at'][:10]}\n{source['text'][:1500]}")
        self._company_details = details
        self._saved_details = '\n'.join(details)
        self._source_choice.clear()
        for source in self.sources:
            self._source_choice.addItem(source['title'][:65] or source['url'], source['url'])
        self._source_choice.setVisible(bool(self.sources))
        self._source_button.setVisible(bool(self.sources))
        self._fit_text.setPlainText(self._saved_details)

    def add_manual_contact(self):
        dialog = ManualContactDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        value = dialog.value.text().strip()
        source_url = dialog.source.text().strip()
        parsed = urlsplit(source_url)
        kind = dialog.kind.currentData()
        valid_url = parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username
        valid_value = is_contact_email(value) if kind == 'email' else (
            sum(char.isdigit() for char in value) >= 7 and sum(char.isdigit() for char in value) <= 15
            and all(char.isdigit() or char in '+() -.' for char in value))
        if not valid_url or not valid_value:
            self.fit_notice.setText('Укажите корректный email или телефон и публичную ссылку на источник.')
            self.fit_notice.show()
            return
        if kind == 'email':
            value = normalize_email(value)
        source_id = self.store.put_source(source_url, 'Ручной источник контакта',
                                          'Публичная ссылка, указанная пользователем для контакта: ' + value)
        scope = 'hq' if kind == 'email' and email_purpose(value)[1] == 'Общий' else ''
        self.store.execute('INSERT INTO company_contacts(company_id,kind,value,source_id,checked_at,scope) '
                           'VALUES(?,?,?,?,?,?) ON CONFLICT(company_id,kind,value) DO UPDATE SET '
                           'source_id=excluded.source_id,checked_at=excluded.checked_at,scope=excluded.scope',
                           (self.company_id, kind, value, source_id, now(), scope))
        self._refresh_contact_details()
        previous = self.email.currentText()
        with QSignalBlocker(self.email):
            self.email.clear()
            self.email.addItems([row['email'] for row in recipient_emails(self.store, self.company_id)])
            index = self.email.findText(value if kind == 'email' else previous)
            if index >= 0:
                self.email.setCurrentIndex(index)
        self.load_permission(self.email.currentText())
        self.permission_save.setEnabled(self.email.count() > 0)
        self.fit_notice.setText('Контакт добавлен вручную. Отдельно сохраните основание и подтверждение перед отправкой.')
        self.fit_notice.show()
        if self.parent() and hasattr(self.parent(), 'refresh_companies'):
            self.parent().refresh_companies()

    def _show_fit(self, status, reason):
        index = self.fit_status.findData(status)
        if index >= 0:
            if not self._has_unsaved_fit():
                self.fit_status.setCurrentIndex(index)
            self._saved_fit_status = status
        self._company_details[:2] = [self.fit_status.itemText(index) if index >= 0 else self.fit_status.currentText(), reason]
        self._saved_details = '\n'.join(self._company_details)
        self._fit_text.setPlainText(self._saved_details)

    def save_fit(self):
        try:
            self.store.set_company_fit_manual(self.product_id, self.company_id,
                                              self.fit_status.currentData(), self.fit_reason.text())
        except ValueError as exc:
            self.fit_notice.setText(str(exc))
            self.fit_notice.show()
            return
        self._show_fit(self.fit_status.currentData(), self.fit_reason.text().strip())
        self._saved_fit_reason = self.fit_reason.text().strip()
        self.fit_notice.setText('Решение сохранено.')
        self.fit_notice.show()
        if self.fit_assess is not None:
            self.fit_assess.setEnabled(False)
            self.fit_assess.setToolTip('Сохранено ручное решение пользователя.')
        if hasattr(self.parent(), 'refresh_companies'):
            self.parent().refresh_companies()

    def _permission_fields(self):
        return self.basis.text(), self.evidence.text(), self.optout.isChecked()

    def _permission_recipient_changed(self, _index):
        if self._permission_fields() != self._saved_permission_fields and not confirm(
                self, 'Несохранённое разрешение',
                'При смене адреса введённые данные разрешения будут потеряны. '
                'Нажмите «Отмена», чтобы вернуться к прежнему адресу и сохранить изменения.',
                'Сменить без сохранения'):
            with QSignalBlocker(self.email):
                self.email.setCurrentIndex(self._permission_index)
            return
        self.load_permission(self.email.currentText())

    def load_permission(self, email):
        email = normalize_email(email)
        row = self.store.one('SELECT * FROM permissions WHERE company_id=? AND normalize_email(email)=? ORDER BY id DESC LIMIT 1', (self.company_id, email)) if email else None
        self.basis.setText(row['basis'] if row else '')
        self.evidence.setText(row['evidence'] if row else '')
        self.optout.setChecked(bool(email and self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (email,))))
        self.restore_contact.setEnabled(self.optout.isChecked())
        self._permission_index = self.email.currentIndex()
        self._saved_permission_fields = self._permission_fields()

    def restore_permission(self):
        email = normalize_email(self.email.currentText())
        if not email or not self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (email,)):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Новое согласие')
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('Снять запрет только для ' + email + '. Укажите новое согласие, полученное после отказа.'))
        proof = QLineEdit()
        proof.setPlaceholderText('Дата, способ получения и подтверждение нового согласия')
        layout.addWidget(proof)
        confirmed = QCheckBox('Подтверждаю, что согласие новое и получено после отказа')
        layout.addWidget(confirmed)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if not dialog.exec():
            return
        evidence = proof.text().strip()
        if not confirmed.isChecked() or not evidence:
            QMessageBox.information(self, 'Новое согласие', 'Укажите подтверждение нового согласия и отметьте его получение после отказа.')
            return
        if not confirm(self, 'Снять запрет?', 'Снять запрет только для ' + email + ' на основании нового согласия?', 'Снять запрет'):
            return
        with self.store.db as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT email FROM opt_out WHERE normalize_email(email)=?', (email,)).fetchone()
            if not current:
                return
            db.execute('INSERT INTO permissions(company_id,email,basis,evidence,created_at) VALUES(?,?,?,?,?)',
                       (self.company_id, email, 'Новое согласие', evidence, now()))
            db.execute('DELETE FROM opt_out WHERE normalize_email(email)=?', (email,))
            db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                       ('mail.opt_out_removed', email + ': новое согласие — ' + evidence, now()))
        self.load_permission(email)

    def _has_unsaved_fit(self):
        return (self.fit_status.currentData() != self._saved_fit_status
                or self.fit_reason.text().strip() != self._saved_fit_reason)

    def _has_unsaved_permission(self):
        return self._permission_fields() != getattr(self, '_saved_permission_fields', self._permission_fields())

    def _confirm_close(self, action, *, check_permission=False):
        if self._has_unsaved_fit():
            if not confirm(self, 'Несохранённая оценка',
                           'Изменения оценки применимости будут потеряны. '
                           'Чтобы сохранить их, вернитесь в карточку и нажмите «Сохранить решение».', action):
                return False
        if check_permission and self._has_unsaved_permission():
            return confirm(self, 'Несохранённое разрешение',
                           'Введённые основание или подтверждение разрешения не сохранены. '
                           'Закрытие карточки удалит эти изменения.', action)
        return True

    def reject(self):
        if self._confirm_close('Закрыть без сохранения оценки', check_permission=True):
            super().reject()

    def save(self):
        if not self._confirm_close('Сохранить без оценки'):
            return
        email = normalize_email(self.email.currentText())
        if self.optout.isChecked():
            if not email:
                return
            self.store.execute('INSERT INTO opt_out(email,reason,created_at) VALUES(?,?,?) ON CONFLICT(email) DO UPDATE SET reason=excluded.reason', (email, 'Запрет пользователя', now()))
        else:
            try:
                save_contact_permission(self.store, self.company_id, email, self.basis.text(), self.evidence.text())
            except ValueError as exc:
                QMessageBox.information(self, 'Разрешение', str(exc))
                return
        self.accept()


class HistoryDialog(QDialog):
    def __init__(self, store, product_id, company_id, parent=None):
        super().__init__(parent)
        self.setWindowTitle('История переписки')
        self.resize(720, 600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        heading = label('История переписки')
        heading.setObjectName('dialogTitle')
        layout.addWidget(heading)
        messages = store.query('''SELECT m.*,a.status AS attempt_status FROM mail_messages m
            LEFT JOIN outbound_attempts a ON a.message_id=m.message_id
            WHERE m.product_id=? AND m.company_id=? ORDER BY m.sent_at,m.id''', (product_id, company_id))
        self.list = QListWidget()
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        for message in messages:
            direction = 'Получено' if message['direction'] in ('incoming', 'inbound') else {
                'sent': 'Отправлено', 'failed': 'Не отправлено', 'sending': 'Отправляется',
                'uncertain': 'Проверяется',
            }.get(message['attempt_status'], 'Исходящее')
            self.list.addItem(f"{message['sent_at'][:16]} · {direction} · {message['subject']}")
        def select(index):
            if index < 0:
                return
            message = messages[index]
            body = message['delivery_body'] if message['delivery_body'] is not None else message['body']
            self.text.setPlainText(f"От: {message['sender']}\nКому: {message['recipient']}\nТема: {message['subject']}\n\n{body}")
        self.list.currentRowChanged.connect(select)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.text, 3)
        if messages:
            self.list.setCurrentRow(0)
        else:
            self.text.setPlainText('Переписки пока нет.')
        close = QPushButton('Закрыть')
        close.clicked.connect(self.accept)
        layout.addWidget(close)


class OfferDialog(QDialog):
    def __init__(self, window, company_id):
        super().__init__(window)
        self.window = window
        self.store = window.store
        self.product_id = window.product_id
        self.company_id = company_id
        self.offer = None
        self.setWindowTitle('Предпросмотр УТП')
        self.resize(740, 640)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        heading = label('Коммерческое предложение')
        heading.setObjectName('dialogTitle')
        layout.addWidget(heading)
        layout.addWidget(label('Кому'))
        self.recipient_choice = QComboBox()
        self.recipient_choice.setObjectName('offerRecipient')
        contacts = recipient_emails(self.store, company_id)
        for contact in contacts:
            mark = ' · головной офис' if contact['purpose'] == 'Общий' else ''
            self.recipient_choice.addItem(contact['email'] + ' · ' + contact['purpose'] + mark, contact['email'])
        preferred = next((index for index, contact in enumerate(contacts) if contact['purpose'] != 'Общий'), -1)
        if len(contacts) == 1:
            # The only available address still needs an explicit send confirmation.
            self.recipient_choice.setCurrentIndex(0)
            self.recipient = contacts[0]['email']
        elif preferred >= 0:
            self.recipient_choice.setCurrentIndex(preferred)
            self.recipient = contacts[preferred]['email']
        else:
            self.recipient_choice.setCurrentIndex(-1)
            self.recipient = ''
        self.recipient_choice.setPlaceholderText(
            'Выберите адрес' if contacts and self.recipient_choice.currentIndex() < 0 else
            ('Email не найден' if not contacts else 'Кому'))
        self.recipient_choice.currentIndexChanged.connect(self.recipient_changed)
        layout.addWidget(self.recipient_choice)
        self.subject = QLineEdit()
        self.subject.setPlaceholderText('Тема письма')
        self.subject.setMaxLength(MAX_SUBJECT_LENGTH)
        layout.addWidget(self.subject)
        self.body = QPlainTextEdit()
        self.body.setPlaceholderText('Готовим персональное предложение…')
        layout.addWidget(self.body, 1)
        self.notice = label('')
        self.notice.setObjectName('notice')
        layout.addWidget(self.notice)
        self.numeric_notice = label('')
        self.numeric_notice.setObjectName('warningNotice')
        self.numeric_notice.hide()
        layout.addWidget(self.numeric_notice)
        self.numeric_timer = QTimer(self)
        self.numeric_timer.setSingleShot(True)
        self.numeric_timer.setInterval(250)
        self.numeric_timer.timeout.connect(self.update_numeric_warnings)
        self.subject.textChanged.connect(lambda *_: self.numeric_timer.start())
        self.body.textChanged.connect(self.numeric_timer.start)
        self.settings_button = QPushButton('Открыть настройки')
        self.settings_button.clicked.connect(self.open_settings)
        self.settings_button.hide()
        layout.addWidget(self.settings_button)
        self.local_draft_button = QPushButton('Составить черновик из сохранённых фактов')
        self.local_draft_button.clicked.connect(self.create_local_draft)
        self.local_draft_button.hide()
        layout.addWidget(self.local_draft_button)
        self.permission_panel = QWidget()
        permission_form = QFormLayout(self.permission_panel)
        permission_form.setContentsMargins(0, 0, 0, 0)
        self.permission_basis = QLineEdit()
        self.permission_basis.setPlaceholderText('Например, согласие получателя')
        self.permission_evidence = QLineEdit()
        self.permission_evidence.setPlaceholderText('Документ, ссылка или дата и способ получения')
        self.permission_button = QPushButton('Сохранить разрешение')
        self.permission_button.clicked.connect(self.save_permission)
        permission_form.addRow(label('Разрешение на контакт для выбранного адреса'))
        permission_form.addRow('Основание', self.permission_basis)
        permission_form.addRow('Подтверждение', self.permission_evidence)
        permission_form.addRow('', self.permission_button)
        self.permission_panel.hide()
        self.permission_button.hide()
        layout.addWidget(self.permission_panel)
        self._permission_email = ''
        self._permission_edits = {}
        row = QHBoxLayout()
        self.regenerate = QPushButton('Переписать')
        self.resolve_delivery = QPushButton('Подтвердить, что письмо не отправлено')
        self.resolve_delivery.clicked.connect(self.confirm_not_sent)
        self.resolve_delivery.hide()
        self.save_button = QPushButton('Сохранить')
        self.send_button = QPushButton('Подтвердить и отправить')
        self.send_button.setObjectName('primary')
        close = QPushButton('Закрыть')
        close.clicked.connect(self.reject)
        self.regenerate.clicked.connect(self.regenerate_offer)
        self.save_button.clicked.connect(self.save)
        self.send_button.clicked.connect(self.send)
        row.addWidget(self.regenerate)
        row.addStretch()
        row.addWidget(self.save_button)
        row.addWidget(close)
        row.addWidget(self.send_button)
        layout.addLayout(row)
        layout.addWidget(self.resolve_delivery)
        self.load_offer()

    def set_busy(self, busy):
        locked = self.delivery_locked()
        self.resolve_delivery.setVisible(not busy and bool(self.uncertain_attempt()))
        for widget in (self.subject, self.body, self.recipient_choice, self.save_button, self.send_button, self.regenerate):
            widget.setEnabled(not busy and not locked)
        self.permission_panel.setEnabled(not busy and not locked)
        self.local_draft_button.setEnabled(not busy and not locked)
        self.update_permission_panel(available=not busy and not locked)
        if busy:
            notice_tone(self.notice, 'info')
            self.notice.setText('GigaChat готовит предложение по сохранённым фактам. Дождитесь результата…')

    def delivery_locked(self):
        return bool(self.offer and self.store.one("""SELECT id FROM outbound_attempts
            WHERE offer_id=? AND status IN ('sending','uncertain','sent') LIMIT 1""", (self.offer['id'],)))

    def uncertain_attempt(self):
        if self.offer:
            return self.store.one("SELECT id,updated_at FROM outbound_attempts WHERE offer_id=? AND status='uncertain'",
                                  (self.offer['id'],))

    def confirm_not_sent(self):
        attempt = self.uncertain_attempt()
        if not attempt:
            return
        if self.window.mail_busy:
            self.notice.setText('Дождитесь завершения проверки почты.')
            return
        if not confirm(self, 'Письмо точно не отправлено?',
                       'Проверьте отправку у почтового провайдера. Отсутствие копии в папке «Отправленные» '
                       'само по себе ничего не доказывает. Если письмо всё же ушло, следующая отправка создаст дубль.',
                       'Подтвердить отсутствие отправки'):
            return
        if self.window.mail_busy:
            self.notice.setText('Дождитесь завершения проверки почты.')
            return
        try:
            self.window.mail.confirm_not_sent(self.offer['id'], attempt['id'], attempt['updated_at'])
        except ValueError as exc:
            self.set_busy(False)
            self.notice.setText(str(exc))
            return
        self.set_busy(False)
        self.notice.setText('Черновик разблокирован. Для отправки снова проверьте и подтвердите письмо.')
        self.window.refresh_companies()

    def recipient_changed(self, *_):
        self.recipient = self.recipient_choice.currentData() or ''
        if hasattr(self, 'permission_panel'):
            self.update_permission_panel(available=self.recipient_choice.isEnabled())
        if self.recipient and getattr(self, '_missing_recipient', False):
            self._missing_recipient = False
            self.notice.setText('Выбран новый получатель. Проверьте письмо и подтвердите отправку.')
        if self.offer and not self.delivery_locked():
            self.store.execute("""UPDATE offers SET approved=0 WHERE id=? AND NOT EXISTS
                (SELECT 1 FROM outbound_attempts WHERE offer_id=offers.id
                 AND status IN ('sending','uncertain','sent'))""", (self.offer['id'],))

    def open_settings(self):
        self.window.open_settings()
        self.reject()

    def update_permission_panel(self, *, available=True):
        if self.recipient != self._permission_email:
            if self._permission_email:
                self._permission_edits[self._permission_email] = (
                    self.permission_basis.text(), self.permission_evidence.text())
            self._permission_email = self.recipient
            basis, evidence = self._permission_edits.get(self.recipient, ('', ''))
            self.permission_basis.setText(basis)
            self.permission_evidence.setText(evidence)
        visible = bool(available and self.offer and self.recipient
                       and self.store.one('SELECT id FROM mail_accounts WHERE id=1 AND connected=1')
                       and not self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (self.recipient,))
                       and not contact_permission(self.store, self.company_id, self.recipient))
        self.permission_panel.setVisible(visible)
        self.permission_button.setVisible(visible)

    def save_permission(self):
        if not self.recipient or self.delivery_locked():
            return False
        try:
            save_contact_permission(self.store, self.company_id, self.recipient,
                                    self.permission_basis.text(), self.permission_evidence.text())
        except ValueError as exc:
            self.notice.setText(str(exc))
            self.update_permission_panel()
            return False
        self.update_permission_panel()
        self.notice.setText('Разрешение для выбранного адреса сохранено.')
        return True

    def generate_from_evidence(self, *, force=False, cancel=None):
        refresh = getattr(getattr(self.window, 'research', None), 'refresh_offer_evidence', None)
        if callable(refresh):
            refresh(self.product_id, self.company_id, cancel=cancel)
        return self.window.ai.generate_offer(self.product_id, self.company_id, force=force, cancel=cancel)

    def create_local_draft(self, *, automatic=False):
        if not self.offer or self.delivery_locked():
            return
        read_card = getattr(self.window.ai, '_card', None)
        if not callable(read_card):
            return
        try:
            card = read_card(self.product_id, self.company_id)
            quotes = re.findall(r'«([^»]{15,380})»', card['reason'])
            excerpts, source_ids = [], []
            for quote in dict.fromkeys(quotes):
                for source in card['sources']:
                    parsed = urlsplit(source['url'])
                    if (source.get('role') != 'market_context' and quote in source['text'] and parsed.scheme in ('http', 'https')
                            and parsed.hostname and not parsed.username):
                        excerpts.append(f'«{" ".join(quote.split())}» ({source["url"]})')
                        source_ids.append(source['id'])
                        break
                if len(excerpts) == 2:
                    break
            if not excerpts:
                raise ValueError('Для черновика нужна сохранённая цитата, подтверждающая применимость товара.')
            if ((self.subject.text().strip() or self.body.toPlainText().strip())
                    and not confirm(self, 'Заменить черновик?', 'Текущий текст будет заменён.', 'Заменить')):
                return
            product = ' '.join(card['product'].split())
            company = ' '.join(card['company'].split())
            subject = ('Предложение: ' + product)[:MAX_SUBJECT_LENGTH]
            facts = '\n'.join(excerpts)
            body = (f'Здравствуйте!\n\nПредлагаю обсудить, пригодится ли компании «{company}» товар «{product}». '
                    f'Повод для обращения — опубликованные сведения о вашей деятельности:\n{facts}'
                    '\n\nЕсли предложение актуально, готов обсудить детали.')
            if card['signature'].strip():
                body += '\n\n' + card['signature'].strip()
            save_offer(self.store, self.offer['id'], subject, body, self.recipient,
                       source_ids=json.dumps(list(dict.fromkeys(source_ids))),
                       reason='Черновик из сохранённых фактов без ИИ.', only_blank=automatic)
        except ValueError as exc:
            if not automatic:
                self.notice.setText(str(exc))
            return
        self.loaded(self.store.one('SELECT * FROM offers WHERE id=?', (self.offer['id'],)))
        self.notice.setText('Черновик из сохранённых фактов без ИИ. Проверьте текст перед отправкой.')
        self.local_draft_button.hide()
        return True

    def load_offer(self):
        row = self.store.one('SELECT * FROM offers WHERE product_id=? AND company_id=?', (self.product_id, self.company_id))
        blank = (row and not row['subject'].strip() and not row['body'].strip()
                 and not (row['approved'] or row['edited'] or row['cache_key'])
                 and not self.store.one('SELECT 1 FROM outbound_attempts WHERE offer_id=? LIMIT 1', (row['id'],)))
        if row and not blank:
            self.loaded(row)
        elif not self.window.has_saved_credential('gigachat_key'):
            self.open_manual_draft()
            if not self.create_local_draft(automatic=True):
                self.notice.setText('Заполните черновик вручную или найдите подтверждение применимости товара для компании. GigaChat можно подключить в настройках.')
        else:
            self._submit_generation()

    def open_manual_draft(self):
        timestamp = now()
        self.store.execute(
            "INSERT INTO offers(product_id,company_id,subject,body,reason,source_ids,created_at,updated_at) "
            "VALUES(?,?,'','',?,'[]',?,?) ON CONFLICT(product_id,company_id) DO NOTHING",
            (self.product_id, self.company_id, 'Черновик создан вручную.', timestamp, timestamp))
        self.loaded(self.store.one('SELECT * FROM offers WHERE product_id=? AND company_id=?',
                                   (self.product_id, self.company_id)))

    def loaded(self, row):
        self.offer = row
        self._missing_recipient = False
        self.subject.setText(row['subject'])
        self.body.setPlainText(row['body'])
        self.update_numeric_warnings()
        if row.get('recipient'):
            index = self.recipient_choice.findData(row['recipient'])
            self._missing_recipient = index < 0
            self.recipient_choice.setPlaceholderText('Выберите другой email' if self._missing_recipient and self.recipient_choice.count() else 'Email не найден')
            self.recipient_choice.setCurrentIndex(index)
            self.recipient = self.recipient_choice.currentData() or ''
        self.set_busy(False)
        self.local_draft_button.hide()
        notice_tone(self.notice, 'info')
        self.notice.setText('Проверьте текст. Отправка — только после подтверждения.')
        if row.get('reason') == 'Черновик из сохранённых фактов без ИИ.':
            self.notice.setText('Черновик из сохранённых фактов без ИИ. Проверьте текст перед отправкой.')
        if self.delivery_locked():
            self.notice.setText('Письмо уже отправлено или его отправка проверяется. Текст доступен для просмотра.')
            if self._missing_recipient:
                self.recipient_choice.setPlaceholderText(row['recipient'])
        elif self._missing_recipient:
            self.notice.setText('Прежний email ' + row['recipient'] + ' больше не доступен в контактах. '
                                + ('Выберите другой адрес получателя.' if self.recipient_choice.count() else 'Добавьте подтверждённый контакт компании.'))
            notice_tone(self.notice, 'warning')

    def update_numeric_warnings(self):
        if not self.offer:
            return []
        checker = getattr(self.window.ai, 'offer_numeric_warnings', None)
        draft = dict(self.offer, subject=self.subject.text(), body=self.body.toPlainText())
        warnings = checker(draft) if checker else self.offer.get('warnings', [])
        text = 'Проверьте цифры и контакты. ' + ' · '.join(warnings[:3]) if warnings else ''
        if len(warnings) > 3:
            text += f' · ещё {len(warnings) - 3}'
        self.numeric_notice.setText(text)
        self.numeric_notice.setToolTip('<div>' + '<br>'.join(map(escape, warnings)) + '</div>' if warnings else '')
        self.numeric_notice.setVisible(bool(warnings))
        return warnings

    def generation_error(self, message):
        if self.offer is None:
            self.open_manual_draft()
            if self.create_local_draft(automatic=True):
                return
        self.set_busy(False)
        notice_tone(self.notice, 'error')
        self.notice.setText(message + ' Черновик можно заполнить или исправить вручную.')
        self.local_draft_button.setVisible(not self.delivery_locked() and callable(getattr(self.window.ai, '_card', None)))
        self.settings_button.setVisible(any(term in message.casefold()
                                           for term in ('ключ', 'подключ', 'квот', 'сверк')))

    def regenerate_offer(self):
        if self.delivery_locked():
            return
        if not confirm(self, 'Переписать УТП?', 'Текущий текст будет заменён. Продолжить?', 'Переписать'):
            return
        # Explicit regeneration never silently overwrites an approved or edited offer.
        self._submit_generation(force=True)

    def _submit_generation(self, *, force=False):
        token = threading.Event()

        def cancel():
            token.set()
            if self.window._closing or not isValid(self):
                return
            if self.offer is None:
                self.open_manual_draft()
            self.set_busy(False)
            self.notice.setText('Подготовка УТП отменена. Отправленный запрос GigaChat может расходовать токены.')

        worker = self.window.submit(lambda emit: self.generate_from_evidence(force=force, cancel=token),
                                    self.loaded, owner=self, failed=self.generation_error,
                                    busy_message='GigaChat составляет коммерческое предложение',
                                    company_id=self.company_id, cancel=cancel, discard_on_cancel=True)
        if worker is None:
            self.generation_error('Дождитесь окончания другой операции и повторите подготовку УТП.')
        else:
            self.set_busy(True)

    def save(self, approved=False):
        if not self.offer:
            return False
        subject, body = self.subject.text().strip(), self.body.toPlainText().strip()
        if '\n' in subject or '\r' in subject:
            self.notice.setText('Тема письма должна занимать одну строку.')
            return False
        if len(subject) > MAX_SUBJECT_LENGTH:
            self.notice.setText(f'Тема письма — не больше {MAX_SUBJECT_LENGTH} символов.')
            return False
        try:
            save_offer(self.store, self.offer['id'], subject, body, self.recipient, approved)
        except ValueError as exc:
            self.notice.setText(str(exc))
            self.set_busy(False)
            return False
        self.notice.setText('Черновик сохранён.')
        return True

    def send(self):
        if self.window.mail_busy or getattr(self.window, 'mail_review_pending', False):
            self.notice.setText('Дождитесь окончания работы с почтой.')
            return
        fit = self.store.one('SELECT status FROM company_fit WHERE product_id=? AND company_id=?',
                             (self.product_id, self.company_id))
        if not fit or fit['status'] != 'FIT':
            self.notice.setText('Подтвердите применимость товара в карточке компании.')
            return
        account = self.store.one('SELECT connected FROM mail_accounts WHERE id=1')
        if not account or not account['connected']:
            self.notice.setText('Для отправки подключите почту в настройках: email, пароль приложения → «Подключить».')
            self.settings_button.show()
            return
        if not self.recipient:
            self.notice.setText('Выберите адрес получателя в поле «Кому».' if self.recipient_choice.count() else
                                'У компании нет email. Отправка станет доступна после добавления подтверждённого контакта.')
            return
        if not self.subject.text().strip() or not self.body.toPlainText().strip():
            self.notice.setText('Заполните тему и текст письма перед отправкой.')
            return
        permission = contact_permission(self.store, self.company_id, self.recipient)
        if self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (self.recipient,)):
            self.notice.setText('Отправка заблокирована: для этого адреса сохранён запрет на письма.')
            self.update_permission_panel(available=False)
            return
        if not permission:
            self.update_permission_panel()
            if not self.permission_basis.text().strip() or not self.permission_evidence.text().strip():
                self.notice.setText('Укажите основание и подтверждение разрешения на контакт для этого адреса.')
                self.permission_basis.setFocus()
                return
        selected_recipient = self.recipient
        if not self.save():
            return
        footer = offer_delivery_body('').strip()
        message = f'Адресат: {selected_recipient}\nВ конец письма будет добавлено: «{footer}»'
        if not permission:
            message += '\nУказанное основание и подтверждение будут сохранены для этого адреса.'
        if self.update_numeric_warnings():
            message += '\n' + self.numeric_notice.text()
        if not confirm(self, 'Отправить письмо?', message, 'Отправить'):
            return
        if selected_recipient != self.recipient:
            return
        if self.window.mail_busy or getattr(self.window, 'mail_review_pending', False):
            self.notice.setText('Дождитесь окончания работы с почтой и подтвердите отправку ещё раз.')
            return
        if not permission and not self.save_permission():
            return
        if not self.save(approved=True):
            return
        expected = {'subject': self.subject.text().strip(), 'body': self.body.toPlainText().strip(),
                    'recipient': self.recipient,
                    'sender': self.store.one('SELECT email FROM mail_accounts WHERE id=1')['email']}
        offer_id = self.offer['id']
        self.set_busy(True)
        self.notice.setText('Отправляем письмо. При неизвестном результате повторная отправка автоматически не выполняется.')
        self.window.mail_cancel.clear()
        self.window.mail_busy = True
        def done(result):
            notice_tone(self.notice, 'success')
            self.notice.setText(str(result))
            self.set_busy(False)
            self.window.refresh_companies()
            self.send_button.setEnabled(False)
        def failed(message):
            notice_tone(self.notice, 'error')
            self.notice.setText(message)
            self.set_busy(False)
            self.window.refresh_companies()
            self.settings_button.setVisible(any(word in message.casefold() for word in ('подключ', 'парол', 'gmail', 'почт', 'настройк')))
        worker = self.window.submit(
            lambda emit: self.window.mail.send_offer(offer_id, recipient=selected_recipient, expected=expected,
                                                     cancel=self.window.mail_cancel), done,
            owner=self, failed=failed, finished=self.window.mail_finished, busy_message='Отправляем письмо',
            company_id=self.company_id)
        if worker is None:
            self.window.mail_busy = False
            self.set_busy(False)
            self.notice.setText('Не удалось начать отправку: дождитесь завершения другой операции и попробуйте снова.')
