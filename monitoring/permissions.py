from django.core.exceptions import PermissionDenied


def can_access_source_files(user):
    return user.has_perms(("monitoring.view_observation", "monitoring.download_source_files"))


def require_source_files(user):
    if not can_access_source_files(user):
        raise PermissionDenied(
            "Для просмотра строк импорта и исходных файлов нужно отдельное право."
        )
