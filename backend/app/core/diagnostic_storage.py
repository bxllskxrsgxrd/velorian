"""Optional diagnostic projections never participate in authorization or financial identity."""
from app.core import diagnostic_context as diagnostics


def usage_links(user_id, conversation_id):
    try:
        context = diagnostics.capture_context()
        if context is None: return {}
        if context.user_id not in (None, user_id) or context.conversation_id not in (None, conversation_id): return {}
        # Revalidate a snapshot instead of trusting arbitrary mutable caller objects.
        context = diagnostics.DiagnosticContext(**vars(context))
        return {'diagnostic_correlation_id': context.correlation_id, 'request_id': context.request_id,
                'generation_run_id': context.generation_run_id}
    except Exception:
        return {}


def origin_links(user_id, conversation_id):
    try:
        context = diagnostics.capture_context()
        if context is None or context.user_id not in (None, user_id) or context.conversation_id not in (None, conversation_id): return {}
        context = diagnostics.DiagnosticContext(**vars(context))
        return {'diagnostic_correlation_id': context.correlation_id, 'origin_request_id': context.request_id,
                'origin_instance_id': context.instance_id}
    except Exception:
        return {}
