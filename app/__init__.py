import os.path
import logging
from flask import Flask
from jinja2 import select_autoescape
from werkzeug.middleware.shared_data import SharedDataMiddleware
from mongoengine import connect

__all__ = {'app'}

app = Flask(__name__)
# Flask caps multipart text fields at 500 KB; Knossos uploads whole debug
# logs as one. MongoDB can't store a document over 16 MB anyway.
app.config['MAX_FORM_MEMORY_SIZE'] = 16 * 1024 * 1024
app.config.from_envvar('NEBULA_SETTINGS')
# Flask escapes by file ending and does not know ".html.j2". Escape
# everything except the plain-text mail templates.
app.jinja_env.autoescape = select_autoescape(disabled_extensions=('txt',), default=True)
app.logger.setLevel(logging.INFO)
connect(host=app.config['MONGO_DB'], connect=False)

from .controllers import user, mod, upload, log, static, track  # noqa

app.add_url_rule('/storage/<filename>', 'storage', build_only=True)
app.wsgi_app = SharedDataMiddleware(app.wsgi_app, {
    '/storage': os.path.join(app.config['FILE_STORAGE'], 'public')
})
