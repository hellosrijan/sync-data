class ApiTrailingSlashMiddleware:
    """Serve /api/v1/x and /api/v1/x/ alike. Django's APPEND_SLASH redirect can't carry a POST body."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path_info.startswith("/api/") and not request.path_info.endswith("/"):
            request.path_info += "/"
        return self.get_response(request)
