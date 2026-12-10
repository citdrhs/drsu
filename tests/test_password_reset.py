"""Real DRSU routes with temporary SQLite, synthetic users and captured mail only."""
import contextlib
import hashlib
import html
import io
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from flask_bcrypt import Bcrypt
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy.exc import SQLAlchemyError

from models import User, db
import reminders  # Keep its model registered once across isolated app modules.


ROOT = Path(__file__).resolve().parents[1]
EMAIL = 'student@example.com'
OTHER = 'another@example.com'
OLD_PASSWORD = 'old-test-password'
NEW_PASSWORD = 'new-test-password'


class QueuedExecutor:
    """Keep mail work off the request path without starting test threads."""
    def __init__(self):
        self.jobs = []

    def submit(self, function, *args, **kwargs):
        future = Future()
        self.jobs.append((future, function, args, kwargs))
        return future

    def drain(self):
        while self.jobs:
            future, function, args, kwargs = self.jobs.pop(0)
            try:
                future.set_result(function(*args, **kwargs))
            except BaseException as error:
                future.set_exception(error)
            future.result()


class PasswordResetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='drsu-password-reset-')
        self.addCleanup(self.temp.cleanup)
        self.executor = QueuedExecutor()
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.dict(os.environ, {
            'DATABASE_URI': 'sqlite:///' + str(Path(self.temp.name) / 'fixture.sqlite'),
            'SECRET_KEY': 'isolated-reset-test-secret',
            'MAIL_SERVER': '127.0.0.1', 'MAIL_PORT': '1',
            'MAIL_USE_TLS': 'false', 'MAIL_USE_SSL': 'false',
            'EMAIL_USERNAME': 'sender@example.com', 'EMAIL_PASSWORD': 'unused',
            'PASSWORD_RESET_BASE_URL': 'https://drhscit.org',
        }))
        self.patches.enter_context(patch('dotenv.load_dotenv', return_value=False))
        self.patches.enter_context(patch('psycopg2.connect', return_value=Mock()))
        self.patches.enter_context(patch('flask_mail.Mail.send', side_effect=AssertionError('No other mail permitted')))
        self.send = self.patches.enter_context(patch('flask_mail.Connection.send'))
        self.patches.enter_context(patch('password_reset._ResetConnection.configure_host', return_value=Mock()))
        self.patches.enter_context(patch('password_reset.ThreadPoolExecutor', return_value=self.executor))
        # create_app uses a module-level Flask app, so each test needs a fresh module.
        module = types.ModuleType('drsu_reset_fixture')
        module.__file__ = str(ROOT / 'app.py')
        self.patches.enter_context(patch.dict(sys.modules, {module.__name__: module}))
        with contextlib.redirect_stdout(io.StringIO()):
            exec(compile((ROOT / 'app.py').read_text(encoding='utf-8'), module.__file__, 'exec'), module.__dict__)
            self.app = module.create_app()
        self.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        self.client = self.app.test_client()
        self.bcrypt = Bcrypt()
        with self.app.app_context():
            for email in (EMAIL, OTHER):
                db.session.add(User(email=email, first_name='Synthetic', last_name='Student',
                                    grade='10', is_admin=False,
                                    password=self.bcrypt.generate_password_hash(OLD_PASSWORD, rounds=4).decode()))
            db.session.commit()
        self.addCleanup(self.close_database)

    def close_database(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def csrf(self, client, path, **options):
        response = client.get(path, **options)
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(match, 'The rendered form must contain Flask-WTF CSRF protection.')
        return html.unescape(match.group(1))

    def request_reset(self, email=EMAIL, client=None, **options):
        client = client or self.client
        csrf = self.csrf(client, '/drsu/forgot-password/')
        return client.post('/drsu/forgot-password/', data={'email': email, 'csrf_token': csrf}, **options)

    def outcome(self, client, response):
        with client.session_transaction() as session:
            flashes = list(session.get('_flashes', []))
        return response.status_code, response.location, flashes

    def mailed_path(self):
        self.request_reset()
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)
        message = self.send.call_args.args[0]
        self.assertEqual(message.recipients, [EMAIL])
        match = re.search(r'https?://[^\s<>"\']+', message.body)
        self.assertIsNotNone(match)
        return urlsplit(match.group(0)).path

    def submit_password(self, path, password=NEW_PASSWORD, client=None, **extra):
        client = client or self.client
        data = {'csrf_token': self.csrf(client, path), 'password': password,
                'confirm_password': password, **extra}
        return client.post(path, data=data)

    def stored_password(self, email=EMAIL):
        with self.app.app_context():
            return db.session.get(User, email).password

    def signed_path(self, payload=None, salt='drsu-password-reset', age=0):
        if payload is None:
            payload = [EMAIL, hashlib.sha256(self.stored_password().encode()).hexdigest()]
        serializer = URLSafeTimedSerializer(self.app.config['SECRET_KEY'])
        with patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=int(time.time()) - age):
            token = serializer.dumps(payload, salt=salt)
        return '/drsu/reset-password/' + token + '/'

    def test_login_page_to_mail_to_password_to_normal_login(self):
        with contextlib.redirect_stdout(io.StringIO()):
            login = self.client.get('/drsu/').get_data(as_text=True)
        self.assertRegex(login, r'''href=["'][^"']*forgot-password[^"']*["']''')
        path = self.mailed_path()
        self.assertTrue(self.bcrypt.check_password_hash(self.stored_password(), OLD_PASSWORD))
        with self.client.session_transaction() as session:
            session.update(email=OTHER, is_admin=True, pending_user={'email': 'pending@example.com'})
        response = self.submit_password(path)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, '/drsu/')
        with self.client.session_transaction() as session:
            self.assertNotIn('email', session)
            self.assertNotIn('is_admin', session)
            self.assertNotIn('pending_user', session)
        self.assertTrue(self.bcrypt.check_password_hash(self.stored_password(), NEW_PASSWORD))
        with contextlib.redirect_stdout(io.StringIO()):
            old_login = self.client.post('/drsu/', data={'email': EMAIL, 'password': OLD_PASSWORD,
                'csrf_token': self.csrf(self.client, response.location)})
            new_login = self.client.post('/drsu/', data={'email': EMAIL, 'password': NEW_PASSWORD,
                'csrf_token': self.csrf(self.client, response.location)})
        self.assertEqual(old_login.status_code, 200)
        self.assertEqual(new_login.location, '/drsu/about/')
        self.assertEqual(self.client.get(new_login.location).status_code, 200)
        with self.client.session_transaction() as session:
            self.assertEqual(session['email'], EMAIL)
            self.assertFalse(session['is_admin'])

    def test_both_login_routes_render_working_forms_and_links_with_script_mount(self):
        for mount in ('', '/portal'):
            for path in ('/', '/drsu/'):
                with self.subTest(mount=mount, path=path), contextlib.redirect_stdout(io.StringIO()):
                    client = self.app.test_client()
                    environment = {'SCRIPT_NAME': mount}
                    response = client.get(path, environ_overrides=environment)
                    self.assertEqual(response.status_code, 200)
                    page = response.get_data(as_text=True)
                    action = re.search(r'''<form\b[^>]*action=["']([^"']+)["']''', page).group(1)
                    self.assertEqual(action, mount + '/drsu/')
                    self.assertRegex(page, r'''href=["']''' + mount + r'''/drsu/forgot-password/["']''')
                    self.assertRegex(page, r'''href=["']''' + mount + r'''/drsu/register/["']''')
                    csrf = html.unescape(re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1))
                    response = client.post(action[len(mount):], environ_overrides=environment,
                        data={'email': EMAIL, 'password': OLD_PASSWORD, 'csrf_token': csrf})
                    self.assertEqual(response.location, mount + '/drsu/about/')
                    with client.session_transaction() as session:
                        self.assertEqual(session['email'], EMAIL)

    def test_login_rejects_missing_or_bad_csrf_even_with_correct_credentials(self):
        for path in ('/', '/drsu/'):
            for token in (None, 'invalid-csrf-token'):
                with self.subTest(path=path, token=token), contextlib.redirect_stdout(io.StringIO()):
                    client = self.app.test_client()
                    self.csrf(client, path)
                    data = {'email': EMAIL, 'password': OLD_PASSWORD}
                    if token is not None:
                        data['csrf_token'] = token
                    with patch.object(Bcrypt, 'check_password_hash') as check_password:
                        response = client.post(path, data=data)
                    self.assertEqual(response.status_code, 200)
                    check_password.assert_not_called()
                    with client.session_transaction() as session:
                        self.assertNotIn('email', session)
                        self.assertNotIn('is_admin', session)

    def test_login_validates_email_and_required_password_before_authentication(self):
        for path in ('/', '/drsu/'):
            for data in ({'email': 'not-an-email', 'password': OLD_PASSWORD},
                         {'email': '', 'password': OLD_PASSWORD},
                         {'email': EMAIL, 'password': ''}):
                with self.subTest(path=path, data=data), contextlib.redirect_stdout(io.StringIO()):
                    client = self.app.test_client()
                    token = self.csrf(client, path)
                    with patch.object(Bcrypt, 'check_password_hash') as check_password:
                        response = client.post(path, data={**data, 'csrf_token': token})
                    self.assertEqual(response.status_code, 200)
                    check_password.assert_not_called()
                    with client.session_transaction() as session:
                        self.assertNotIn('email', session)

    def test_unknown_and_pending_addresses_have_same_result_without_mail(self):
        known_response = self.request_reset()
        expected = self.outcome(self.client, known_response)
        self.assertEqual(self.send.call_count, 0, 'Account lookup and mail must be deferred.')
        for email in ('missing@example.com', 'pending@example.com'):
            client = self.app.test_client()
            with client.session_transaction() as session:
                session['pending_user'] = {'email': email}
            response = self.request_reset(email, client)
            self.assertEqual(self.outcome(client, response), expected)
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)
        with self.app.app_context():
            self.assertEqual(User.query.count(), 2)

    def test_actual_registration_confirmation_makes_account_eligible(self):
        email = 'confirmed@example.com'
        with self.client.session_transaction() as session:
            session['pending_user'] = dict(email=email, first_name='Synthetic', last_name='Registration',
                password=self.bcrypt.generate_password_hash(OLD_PASSWORD, rounds=4).decode(),
                is_admin=False, grade='10')
        self.request_reset(email)
        self.executor.drain()
        self.assertEqual(self.send.call_count, 0)
        token = URLSafeTimedSerializer(self.app.config['SECRET_KEY']).dumps(email, salt='email-confirm-salt')
        with contextlib.redirect_stdout(io.StringIO()):
            response = self.client.get('/confirm/' + token + '/')
        self.assertEqual(response.location, '/drsu/')
        with patch('password_reset.monotonic', return_value=time.monotonic() + 61):
            self.request_reset(email)
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[0].recipients, [email])

    def test_email_is_only_sent_to_saved_account_not_extra_form_destination(self):
        csrf = self.csrf(self.client, '/drsu/forgot-password/')
        self.client.post('/drsu/forgot-password/', data={
            'email': EMAIL, 'csrf_token': csrf, 'recipient': OTHER, 'to': OTHER,
        })
        self.executor.drain()
        self.assertEqual(self.send.call_args.args[0].recipients, [EMAIL])
        path = urlsplit(re.search(r'https?://[^\s<>"\']+', self.send.call_args.args[0].body).group(0)).path
        other_hash = self.stored_password(OTHER)
        self.submit_password(path, email=OTHER)
        self.assertEqual(self.stored_password(OTHER), other_hash)
        self.assertTrue(self.bcrypt.check_password_hash(self.stored_password(), NEW_PASSWORD))

    def test_mail_failure_does_not_reveal_account_or_change_password(self):
        old_hash = self.stored_password()
        self.send.side_effect = RuntimeError('mock SMTP unavailable')
        response = self.request_reset()
        expected = self.outcome(self.client, response)
        self.executor.drain()
        unknown = self.app.test_client()
        response = self.request_reset('missing@example.com', unknown)
        self.assertEqual(self.outcome(unknown, response), expected)
        self.executor.drain()
        self.assertEqual(self.stored_password(), old_hash)

    def test_host_and_forwarded_host_cannot_change_mail_destination_url(self):
        self.request_reset(headers={'Host': 'attacker.example', 'X-Forwarded-Host': 'attacker.example',
                                    'X-Forwarded-Proto': 'http'})
        # Host changes the cookie domain, so this request must be rejected for CSRF.
        self.assertEqual(len(self.executor.jobs), 0)
        attacker = self.app.test_client()
        csrf = self.csrf(attacker, 'https://attacker.example/drsu/forgot-password/')
        attacker.post('https://attacker.example/drsu/forgot-password/', data={'email': EMAIL, 'csrf_token': csrf},
                      headers={'X-Forwarded-Host': 'elsewhere.example', 'X-Forwarded-Proto': 'http'})
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)
        body = self.send.call_args.args[0].body
        self.assertIn('https://drhscit.org/drsu/reset-password/', body)
        self.assertNotIn('attacker.example', body)
        self.assertNotIn('elsewhere.example', body)

    def test_csrf_and_invalid_email_prevent_dispatch(self):
        for data in ({'email': EMAIL}, {'email': EMAIL, 'csrf_token': 'bad'},
                     {'email': 'not an email', 'csrf_token': self.csrf(self.client, '/drsu/forgot-password/')},
                     {'email': ('a' * 201) + '@example.com', 'csrf_token': self.csrf(self.client, '/drsu/forgot-password/')}):
            with self.subTest(data=data):
                response = self.client.post('/drsu/forgot-password/', data=data)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(self.executor.jobs), 0)
        self.assertEqual(self.send.call_count, 0)

    def test_csrf_and_bad_passwords_do_not_consume_token(self):
        path = self.mailed_path()
        old_hash = self.stored_password()
        for data in ({'password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD},
                     {'password': 'short', 'confirm_password': 'short'},
                     {'password': NEW_PASSWORD, 'confirm_password': 'different'},
                     {'password': 'a' * 73, 'confirm_password': 'a' * 73},
                     {'password': 'é' * 37, 'confirm_password': 'é' * 37},
                     {'password': 'long\x00password', 'confirm_password': 'long\x00password'}):
            if data['password'] != NEW_PASSWORD or data.get('confirm_password') != NEW_PASSWORD:
                data['csrf_token'] = self.csrf(self.client, path)
            with self.subTest(password=repr(data['password'])):
                response = self.client.post(path, data=data)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.stored_password(), old_hash)
        self.assertEqual(self.submit_password(path).location, '/drsu/')

    def test_maximum_utf8_password_is_accepted_without_truncation(self):
        password = 'é' * 36
        path = self.mailed_path()
        self.assertEqual(self.submit_password(path, password).location, '/drsu/')
        self.assertTrue(self.bcrypt.check_password_hash(self.stored_password(), password))

    def test_database_save_failure_keeps_old_password_and_link_usable(self):
        path = self.mailed_path()
        old_hash = self.stored_password()
        with patch('sqlalchemy.orm.session.Session.commit', side_effect=SQLAlchemyError('mock database failure')):
            response = self.submit_password(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Could not save your password', response.get_data(as_text=True))
        self.assertEqual(self.stored_password(), old_hash)
        self.assertEqual(self.submit_password(path).location, '/drsu/')

    def test_expired_tampered_wrong_purpose_and_malformed_tokens_are_rejected(self):
        old_hash = self.stored_password()
        paths = [self.signed_path(age=1801), self.signed_path(salt='email-confirm-salt'),
                 self.signed_path(payload=[]), self.signed_path(payload={'email': EMAIL}),
                 self.signed_path(payload=[EMAIL, 123]), self.signed_path(payload=[EMAIL, 'é']),
                 self.signed_path(payload=['missing@example.com', '0' * 64]),
                 '/drsu/reset-password/not-a-real-token/']
        good = self.signed_path()
        signature_start = good.rfind('.') + 1
        paths.append(good[:signature_start] + ('A' if good[signature_start] != 'A' else 'B') + good[signature_start + 1:])
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, '/drsu/forgot-password/')
                response = self.client.post(path, data={'password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD})
                self.assertEqual(response.location, '/drsu/forgot-password/')
        self.assertEqual(self.stored_password(), old_hash)

    def test_get_does_not_consume_link_and_success_invalidates_all_old_links(self):
        first = self.mailed_path()
        second = self.signed_path(age=1)
        self.assertEqual(self.client.get(first).status_code, 200)
        self.assertEqual(self.client.get(first).status_code, 200)
        self.assertEqual(self.submit_password(second).location, '/drsu/')
        for path in (first, second):
            self.assertEqual(self.client.get(path).location, '/drsu/forgot-password/')
        self.assertTrue(self.bcrypt.check_password_hash(self.stored_password(), NEW_PASSWORD))

    def test_concurrent_use_of_one_link_changes_password_exactly_once(self):
        path = self.mailed_path()
        clients = [self.app.test_client(), self.app.test_client()]
        tokens = [self.csrf(client, path) for client in clients]
        barrier = threading.Barrier(2)
        original = Bcrypt.generate_password_hash

        def synchronized_hash(bcrypt, password, *args, **kwargs):
            barrier.wait(timeout=5)
            return original(bcrypt, password, rounds=4)

        def reset(index):
            return clients[index].post(path, data={'csrf_token': tokens[index],
                'password': NEW_PASSWORD + str(index), 'confirm_password': NEW_PASSWORD + str(index)})

        with patch.object(Bcrypt, 'generate_password_hash', synchronized_hash), ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(reset, range(2)))
        self.assertEqual(sum(response.location == '/drsu/' for response in responses), 1)
        final_hash = self.stored_password()
        self.assertEqual(sum(self.bcrypt.check_password_hash(final_hash, NEW_PASSWORD + str(index))
                             for index in range(2)), 1)

    def test_token_pages_and_redirects_are_not_cached_or_referred(self):
        for path in ('/drsu/forgot-password/', self.mailed_path(), '/drsu/reset-password/bad/'):
            response = self.client.get(path)
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')

    def test_repeat_requests_are_throttled_and_queue_is_bounded(self):
        expected = self.outcome(self.client, self.request_reset())
        response = self.request_reset()
        self.assertEqual(self.outcome(self.client, response), expected)
        self.assertEqual(len(self.executor.jobs), 1)
        for index in range(12):
            client = self.app.test_client()
            response = self.request_reset('request' + str(index) + '@example.com', client)
            self.assertEqual(self.outcome(client, response), expected)
        self.assertLessEqual(len(self.executor.jobs), 8)
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)
        self.request_reset('after-drain@example.com', self.app.test_client())
        self.assertEqual(len(self.executor.jobs), 1)

    def test_failed_dispatch_does_not_leak_queue_capacity_or_account_status(self):
        expected = None
        with patch.object(self.executor, 'submit', side_effect=RuntimeError('mock executor failure')):
            for index in range(10):
                client = self.app.test_client()
                response = self.request_reset('failure' + str(index) + '@example.com', client)
                actual = self.outcome(client, response)
                expected = expected or actual
                self.assertEqual(actual, expected)
        response = self.request_reset()
        self.assertEqual(self.outcome(self.client, response), expected)
        self.assertEqual(len(self.executor.jobs), 1)
        self.executor.drain()
        self.assertEqual(self.send.call_count, 1)


class ResetConnectionTests(unittest.TestCase):
    def test_reset_mail_has_timeout_and_preserves_existing_tls_auth(self):
        from password_reset import _ResetConnection
        state = types.SimpleNamespace(server='mock.smtp.example', port=587,
            use_ssl=False, use_tls=True, username='mock-user', password='mock-secret')
        with patch('password_reset.smtplib.SMTP') as smtp:
            host = _ResetConnection(state).configure_host()
        smtp.assert_called_once_with(state.server, state.port, timeout=10)
        self.assertIs(host, smtp.return_value)
        self.assertEqual(host.mock_calls, [unittest.mock.call.starttls(),
                                         unittest.mock.call.login('mock-user', 'mock-secret')])

    def test_ssl_mail_uses_timeout_and_closes_failed_auth_connection(self):
        from password_reset import _ResetConnection
        state = types.SimpleNamespace(server='mock.smtp.example', port=465,
            use_ssl=True, use_tls=False, username='mock-user', password='mock-secret')
        with patch('password_reset.smtplib.SMTP_SSL') as smtp:
            smtp.return_value.login.side_effect = RuntimeError('mock auth failure')
            with self.assertRaises(RuntimeError):
                _ResetConnection(state).configure_host()
        smtp.assert_called_once_with(state.server, state.port, timeout=10)
        smtp.return_value.starttls.assert_not_called()
        smtp.return_value.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
