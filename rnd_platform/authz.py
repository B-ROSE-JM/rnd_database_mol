from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied


def require_permission(permission_codename):
    def decorator(view_func):
        @login_required(login_url='/admin/login/')
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.has_perm(permission_codename):
                raise PermissionDenied
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator
