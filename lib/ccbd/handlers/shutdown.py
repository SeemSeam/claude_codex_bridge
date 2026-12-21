from __future__ import annotations

def build_shutdown_handler(app):
    def handle(payload: dict) -> dict:
        del payload
        summary = app.execute_project_stop(
            force=False,
            trigger='shutdown',
            reason='shutdown',
            clear_start_policy=True,
        )
        # A worker that refused the graceful stop keeps its pane, and the daemon keeps serving.
        after_response = None if summary.unsettled_workers else app.socket_server.request_shutdown
        return summary.to_record(), after_response

    return handle
