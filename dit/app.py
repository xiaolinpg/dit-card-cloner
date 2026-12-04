"""
Flask application factory.
"""

from flask import Flask

from . import config
from .log import set_sse_pusher
from .state import push_log_to_sse
from .routes.common import common_bp
from .routes.phase1 import phase1_bp
from .routes.phase2 import phase2_bp


def create_app():
    """Create and configure the Flask application."""
    app = Flask(__name__, template_folder='templates')

    # Register the SSE push callback (log -> state)
    set_sse_pusher(push_log_to_sse)

    # Register the blueprints
    app.register_blueprint(common_bp)
    app.register_blueprint(phase1_bp)
    app.register_blueprint(phase2_bp)

    return app
