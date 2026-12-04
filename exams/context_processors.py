from .services import participant_name


def participant(request):
    """`display_name` for templates: the nickname chosen when joining a game."""
    return {"display_name": participant_name(getattr(request, "user", None))}
