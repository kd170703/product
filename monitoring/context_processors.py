from .permissions import can_access_source_files


def navigation(request):
    user = getattr(request, "user", None)
    can_edit = bool(
        user
        and user.is_authenticated
        and (user.is_superuser or user.has_perm("monitoring.add_observation"))
    )
    source_access = bool(user and can_access_source_files(user))
    return {
        "can_access_source_files": source_access,
        "can_import": can_edit and source_access,
        "can_edit": can_edit,
        "can_administer": bool(
            user
            and user.is_authenticated
            and (user.is_superuser or user.has_perm("monitoring.change_source"))
        ),
    }
