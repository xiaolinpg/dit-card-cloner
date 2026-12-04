"""
DIT entry point.
python -m dit
"""

import argparse
import os
import sys

from . import __version__
from . import config
from .app import create_app


def main():
    # Do not intercept SIGINT - let Flask/Werkzeug handle Ctrl+C for a graceful
    # exit. A running Pipeline Pool is terminated automatically by its context
    # manager when the process exits.

    parser = argparse.ArgumentParser(
        description=f'DIT two-phase safe cloning system v{__version__}',
    )
    parser.add_argument('--port', type=int, default=8080, help='Server port')
    parser.add_argument('--host', type=str, default='0.0.0.0', help='Bind address')
    args = parser.parse_args()

    # Print startup information
    log_path = os.path.abspath(config.LOG_FILE)
    print("=" * 60)
    print(f"🎬 DIT two-phase safe cloning system v{__version__}")
    print(f"Pipeline concurrency limit: {config.PIPELINE_WORKERS_MAX} workers")
    print(f"Block size: {config.BLOCK_SIZE // 1024 // 1024}MB")
    print(f"Large file threshold: {config.LARGE_FILE_THRESHOLD // 1024 // 1024}MB")
    print(f"APFS clone: {'enabled' if config.USE_APFS_CLONE else 'disabled'}")
    print(f"Local log: {log_path}")
    print("=" * 60)
    print(f"Server URL: http://127.0.0.1:{args.port}")
    print("=" * 60)

    app = create_app()
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == '__main__':
    main()
