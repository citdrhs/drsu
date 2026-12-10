"""DRSU password recovery using the existing account, signer and mail services."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from hmac import compare_digest
from threading import BoundedSemaphore, Lock
from time import monotonic
import os
import smtplib

from flask import flash, redirect, render_template, request, session, url_for
from flask_mail import Connection, Message
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.exc import SQLAlchemyError

from forms import ForgotPasswordForm, ResetPasswordForm
from models import db, User


class _ResetConnection(Connection):
    def configure_host(self):
        # Bound reset-worker time without changing other app mail or socket defaults.
        smtp = smtplib.SMTP_SSL if self.mail.use_ssl else smtplib.SMTP
        host = smtp(self.mail.server, self.mail.port, timeout=10)
        try:
            if self.mail.use_tls:
                host.starttls()
            if self.mail.username and self.mail.password:
                host.login(self.mail.username, self.mail.password)
            return host
        except Exception:
            host.close()
            raise


def init_password_reset(app, bcrypt):
    app.config.setdefault('PASSWORD_RESET_BASE_URL',
                          os.environ.get('PASSWORD_RESET_BASE_URL', 'https://drhscit.org'))
    signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='drsu-password-reset')
    workers = ThreadPoolExecutor(max_workers=2)
    available = BoundedSemaphore(8)
    recent = OrderedDict()
    recent_lock = Lock()

    def fingerprint(user):
        return sha256(user.password.encode('utf-8')).hexdigest()

    def send_link(email):
        try:
            with app.app_context():
                # Registration inserts User only after confirming its email link.
                user = db.session.get(User, email)
                if user:
                    token = signer.dumps([user.email, fingerprint(user)])
                    # Never trust the request Host or a submitted return address.
                    link = app.config['PASSWORD_RESET_BASE_URL'].rstrip('/') + '/drsu/reset-password/' + token + '/'
                    message = Message('Reset your DRSU password',
                                      sender=app.config['MAIL_USERNAME'], recipients=[user.email])
                    message.body = ('Use this link to choose a new DRSU password within 30 minutes:\n\n'
                                    + link + '\n\nIf you did not request this, ignore this email. '
                                    'Your password has not changed.')
                    with _ResetConnection(app.extensions['mail']) as connection:
                        message.send(connection)
        except Exception:
            app.logger.error('Password reset email could not be delivered.')
        finally:
            available.release()

    @app.route('/forgot-password', methods=['GET', 'POST'], strict_slashes=False)
    @app.route('/drsu/forgot-password/', methods=['GET', 'POST'])
    def forgot_password():
        form = ForgotPasswordForm()
        if form.validate_on_submit():
            email = form.email.data.strip()
            now = monotonic()
            with recent_lock:
                key = email.casefold()
                allowed = now - recent.get(key, float('-inf')) >= 60
                if allowed:
                    recent[key] = now
                    recent.move_to_end(key)
                    if len(recent) > 1024:
                        recent.popitem(last=False)
            # Queue both known and unknown emails, so SMTP time cannot reveal accounts.
            if allowed and available.acquire(blocking=False):
                try:
                    workers.submit(send_link, email)
                except Exception:
                    available.release()
                    app.logger.error('Password reset request could not be queued.')
            flash('If an account exists for that email, a reset link will be emailed. '
                  'Check your inbox and spam folder. You can try again in a minute.', 'info')
            return redirect(url_for('forgot_password'))
        return render_template('password_reset.html', form=form, resetting=False)

    @app.route('/reset-password/<token>', methods=['GET', 'POST'], strict_slashes=False)
    @app.route('/drsu/reset-password/<token>/', methods=['GET', 'POST'])
    def reset_password(token):
        user = None
        try:
            data = signer.loads(token, max_age=1800)
            if isinstance(data, list) and len(data) == 2 and all(isinstance(value, str) for value in data):
                user = db.session.get(User, data[0])
                if user and not compare_digest(fingerprint(user), data[1]):
                    user = None
        except (BadData, TypeError, ValueError):
            user = None
        if not user:
            flash('That reset link is invalid, expired or already used. Request a new link.', 'danger')
            return redirect(url_for('forgot_password'))
        form = ResetPasswordForm()
        if form.validate_on_submit():
            new_password = bcrypt.generate_password_hash(form.password.data).decode('utf-8')
            try:
                # Only one request can replace this hash, even with simultaneous clicks.
                changed = User.query.filter_by(email=user.email, password=user.password).update(
                    {User.password: new_password}, synchronize_session=False)
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                app.logger.error('Password reset could not be saved.')
                flash('Could not save your password right now. Please try again.', 'danger')
                return render_template('password_reset.html', form=form, resetting=True)
            if changed != 1:
                flash('That reset link is invalid, expired or already used. Request a new link.', 'danger')
                return redirect(url_for('forgot_password'))
            session.clear()
            flash('Your password has been reset. Log in with your new password.', 'success')
            return redirect(url_for('index'))
        return render_template('password_reset.html', form=form, resetting=True)

    @app.after_request
    def protect_reset_pages(response):
        if request.endpoint in {'forgot_password', 'reset_password'}:
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Referrer-Policy'] = 'no-referrer'
        return response
