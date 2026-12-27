from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

SECTIONS = [
    ("sociology", "Социология"),
    ("fintest", "Финтест"),
    ("statistics", "Социально-экономические показатели"),
    ("irfk", "ИРФК"),
    ("quiz", "Онлайн-зачёт"),
]
PERIOD_KINDS = [
    ("stock", "Остаток на дату"),
    ("flow", "Значение за период"),
    ("cumulative", "Накопительный итог"),
    ("unknown", "Период источника"),
]
DATA_STATES = [("value", "Значение"), ("missing", "Нет данных"), ("na", "Неприменимо")]
STATUS = [
    ("pending", "Исходные данные"),
    ("verified", "Проверено"),
    ("conflict", "Есть расхождение"),
]


class Topic(models.Model):
    slug = models.SlugField(unique=True, verbose_name="Код рубрики")
    name = models.CharField("Название", max_length=250)
    order = models.PositiveSmallIntegerField(default=0, verbose_name="Порядок")

    class Meta:
        ordering = ["order", "name"]
        verbose_name = "Тема"
        verbose_name_plural = "Темы"

    def __str__(self):
        return self.name


class TopicAlias(models.Model):
    name = models.CharField("Вариант названия", max_length=250, unique=True)
    topic = models.ForeignKey(
        Topic, on_delete=models.PROTECT, related_name="aliases", verbose_name="Тема"
    )

    class Meta:
        verbose_name = "Соответствие рубрик"
        verbose_name_plural = "Соответствия рубрик"

    def __str__(self):
        return f"{self.name} → {self.topic}"


class Source(models.Model):
    name = models.CharField("Название", max_length=300)
    bootstrap_key = models.CharField(
        max_length=50,
        unique=True,
        null=True,
        blank=True,
        editable=False,
        verbose_name="Ключ начальной настройки",
    )
    url = models.URLField("Адрес данных", max_length=2000, blank=True)
    publications_url = models.URLField("Страница публикаций", max_length=2000, blank=True)
    adapter = models.CharField(
        "Загрузчик",
        max_length=50,
        default="xlsx",
        choices=[
            ("registry", "Реестр ЦФГ"),
            ("xlsx", "Таблица Excel"),
            ("csv", "Таблица CSV"),
            ("json", "Данные JSON"),
            ("cbr_deposits", "Банк России · вклады"),
            ("cbr_cards", "Банк России · карты"),
            ("rosstat_income", "Росстат · доходы"),
            ("fns_social", "ФНС · социальные вычеты"),
            ("folder", "Папка импорта"),
        ],
    )
    mapping = models.JSONField("Соответствие полей и параметры", default=dict, blank=True)
    territory = models.CharField("Территория", max_length=150, default="Москва")
    unit = models.CharField("Единица", max_length=100, blank=True)
    frequency = models.CharField(
        "Частота проверки",
        max_length=20,
        default="monthly",
        choices=[("monthly", "Ежемесячно"), ("daily", "Ежедневно"), ("manual", "По запросу")],
    )
    schedule_day = models.PositiveSmallIntegerField(
        "День месяца", default=5, validators=[MinValueValidator(1), MaxValueValidator(28)]
    )
    schedule_time = models.TimeField("Время проверки", default="09:00")
    timezone = models.CharField("Часовой пояс", max_length=80, default="Europe/Moscow")
    enabled = models.BooleanField("Расписание включено", default=False)
    hold_reason = models.TextField("Причина приостановки импорта", blank=True)
    next_due = models.DateTimeField("Следующая проверка", null=True, blank=True)
    last_checked = models.DateTimeField("Последняя проверка", null=True, blank=True)
    last_success = models.DateTimeField("Последнее успешное обновление", null=True, blank=True)
    last_publication_date = models.DateField("Дата публикации", null=True, blank=True)
    status = models.CharField("Состояние", max_length=30, default="not_checked")
    last_error = models.TextField("Последняя ошибка", blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Источник"
        verbose_name_plural = "Источники"
        indexes = [models.Index(fields=["enabled", "next_due"], name="source_due_idx")]

    @property
    def import_block_reason(self):
        from .services.adapters import configuration_hold

        return self.hold_reason.strip() or configuration_hold(self.adapter, self.mapping)

    def __str__(self):
        return self.name


class Publication(models.Model):
    source = models.ForeignKey(
        Source, on_delete=models.PROTECT, related_name="publications", verbose_name="Источник"
    )
    url = models.CharField(max_length=2000, blank=True, verbose_name="Адрес публикации")
    title = models.CharField(max_length=500, blank=True, verbose_name="Название")
    checksum = models.CharField(max_length=64, verbose_name="Контрольная сумма")
    file = models.FileField(upload_to="publications/%Y/%m/", verbose_name="Файл")
    published_at = models.DateField(null=True, blank=True, verbose_name="Дата публикации")
    loaded_at = models.DateTimeField(default=timezone.now, verbose_name="Дата загрузки")
    metadata = models.JSONField(default=dict, blank=True, verbose_name="Метаданные")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "url", "checksum"], name="unique_publication_content"
            )
        ]
        verbose_name = "Исходная публикация"
        verbose_name_plural = "Исходные публикации"

    def __str__(self):
        return self.title or self.url or self.file.name


class Study(models.Model):
    code = models.CharField(max_length=100, unique=True, verbose_name="Код")
    name = models.CharField("Название", max_length=400)
    description = models.TextField(blank=True, verbose_name="Описание")

    class Meta:
        verbose_name = "Исследование"
        verbose_name_plural = "Исследования"

    def __str__(self):
        return self.name


class Wave(models.Model):
    study = models.ForeignKey(Study, on_delete=models.PROTECT, verbose_name="Исследование")
    code = models.CharField(max_length=150, verbose_name="Код")
    name = models.CharField(max_length=300, verbose_name="Название")
    start = models.DateField(null=True, blank=True, verbose_name="Начало")
    end = models.DateField(null=True, blank=True, verbose_name="Окончание")
    base = models.PositiveIntegerField(null=True, blank=True, verbose_name="База расчёта")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["study", "code"], name="unique_study_wave")]
        verbose_name = "Волна"
        verbose_name_plural = "Волны"

    def __str__(self):
        return self.name


class Indicator(models.Model):
    quarterly_expected = models.BooleanField("Ожидается каждый квартал", default=False)
    is_active = models.BooleanField("В активном реестре", default=True)
    deleted_at = models.DateTimeField("Дата удаления из реестра", null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="removed_indicators",
        verbose_name="Удалил",
    )
    code = models.CharField("Код", max_length=150, unique=True)
    name = models.TextField("Показатель")
    section = models.CharField("Раздел", max_length=20, choices=SECTIONS)
    unit = models.CharField("Единица измерения", max_length=100, blank=True)
    period_kind = models.CharField(
        "Тип периода", max_length=20, choices=PERIOD_KINDS, default="unknown"
    )
    definition = models.TextField("Определение", blank=True)
    notes = models.TextField("Замечания", blank=True)
    topics = models.ManyToManyField(
        Topic, blank=True, related_name="indicators", verbose_name="Темы"
    )
    source = models.ForeignKey(
        Source, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Источник"
    )

    class Meta:
        ordering = ["section", "code"]
        verbose_name = "Показатель"
        verbose_name_plural = "Показатели"

    def __str__(self):
        return self.name


class Question(models.Model):
    indicator = models.OneToOneField(
        Indicator, on_delete=models.PROTECT, related_name="question", verbose_name="Показатель"
    )
    study = models.ForeignKey(
        Study, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Исследование"
    )
    multiple_choice = models.BooleanField(
        "Множественный выбор", null=True, blank=True, default=None
    )

    class Meta:
        verbose_name = "Вопрос"
        verbose_name_plural = "Вопросы"

    def __str__(self):
        return self.indicator.name


class QuestionVersion(models.Model):
    question = models.ForeignKey(
        Question, on_delete=models.PROTECT, related_name="versions", verbose_name="Вопрос"
    )
    version = models.PositiveIntegerField(default=1, verbose_name="Версия")
    text = models.TextField(verbose_name="Текст")
    effective_from = models.DateField(null=True, blank=True, verbose_name="Дата вступления в силу")
    notes = models.TextField(blank=True, verbose_name="Примечания")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["question", "version"], name="unique_question_version")
        ]
        verbose_name = "Версия вопроса"
        verbose_name_plural = "Версии вопросов"

    def __str__(self):
        return f"{self.text[:80]} (v{self.version})"


class AnswerOption(models.Model):
    question_version = models.ForeignKey(
        QuestionVersion,
        on_delete=models.PROTECT,
        related_name="options",
        verbose_name="Версия вопроса",
    )
    code = models.CharField(max_length=100, verbose_name="Код")
    label = models.TextField(verbose_name="Подпись")
    is_correct = models.BooleanField(null=True, blank=True, verbose_name="Правильный ответ")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["question_version", "code"], name="unique_answer_option"
            )
        ]
        verbose_name = "Вариант ответа"
        verbose_name_plural = "Варианты ответов"

    def __str__(self):
        return self.label


class Methodology(models.Model):
    code = models.CharField(max_length=100, verbose_name="Код")
    version = models.PositiveIntegerField(default=1, verbose_name="Версия")
    name = models.CharField(max_length=300, verbose_name="Название")
    description = models.TextField(blank=True, verbose_name="Описание")
    approved = models.BooleanField("Методика согласована", default=False)
    source = models.ForeignKey(
        Publication, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Источник"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["code", "version"], name="unique_methodology_version")
        ]
        verbose_name = "Версия методики"
        verbose_name_plural = "Версии методики"

    def __str__(self):
        return f"{self.name} v{self.version}"


class Formula(models.Model):
    indicator = models.ForeignKey(
        Indicator, on_delete=models.PROTECT, related_name="formulas", verbose_name="Показатель"
    )
    methodology = models.ForeignKey(Methodology, on_delete=models.PROTECT, verbose_name="Методика")
    expression = models.JSONField("Формула (JSON)", default=dict)

    # {operation:ratio|sum|weighted_ratio, components:[code,...], multiplier:'100'}
    class Meta:
        verbose_name = "Формула"
        verbose_name_plural = "Формулы"

    def __str__(self):
        return f"{self.indicator.code}: {self.methodology}"


class Observation(models.Model):
    report_year = models.PositiveSmallIntegerField("Отчётный год", null=True, editable=False)
    report_quarter = models.PositiveSmallIntegerField("Отчётный квартал", null=True, editable=False)
    range_start = models.DateField("Начало для поиска", null=True, editable=False)
    range_end = models.DateField("Окончание для поиска", null=True, editable=False)

    def set_calendar(self):
        from .services.periods import calendar_fields

        for field, value in calendar_fields(self).items():
            setattr(self, field, value)

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or set(fields) & {
            "period_start",
            "period_end",
            "period_kind",
            "period_label",
        }:
            self.set_calendar()
            if fields is not None:
                kwargs["update_fields"] = {
                    *fields,
                    "report_year",
                    "report_quarter",
                    "range_start",
                    "range_end",
                }
        return super().save(*args, **kwargs)

    dimension_key = models.CharField(max_length=64, unique=True, verbose_name="Ключ наблюдения")
    indicator = models.ForeignKey(
        Indicator, on_delete=models.PROTECT, related_name="observations", verbose_name="Показатель"
    )
    question_version = models.ForeignKey(
        QuestionVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Версия вопроса",
    )
    answer_option = models.ForeignKey(
        AnswerOption, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Вариант ответа"
    )
    wave = models.ForeignKey(
        Wave, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Волна исследования"
    )
    territory = models.CharField("Территория", max_length=150)
    period_start = models.DateField("Начало периода", null=True, blank=True)
    period_end = models.DateField("Конец периода / дата", null=True, blank=True)
    period_label = models.CharField("Период в источнике", max_length=300)
    period_kind = models.CharField(
        "Тип периода", max_length=20, choices=PERIOD_KINDS, default="unknown"
    )
    group = models.CharField("Группа респондентов", max_length=300, blank=True)
    answer = models.CharField("Вариант ответа", max_length=1500, blank=True)
    current_version = models.ForeignKey(
        "ObservationVersion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Текущая версия",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")

    class Meta:
        ordering = ["pk"]
        verbose_name = "Наблюдение"
        verbose_name_plural = "Наблюдения"
        indexes = [
            models.Index(fields=["report_year", "report_quarter"], name="obs_report_period_idx"),
            models.Index(fields=["period_end"], name="obs_end_idx"),
            models.Index(fields=["territory", "period_end"], name="obs_area_end_idx"),
        ]

    def __str__(self):
        return f"{self.indicator.code}, {self.period_label}, {self.territory}"


class ObservationVersion(models.Model):
    observation = models.ForeignKey(
        Observation, on_delete=models.PROTECT, related_name="versions", verbose_name="Наблюдение"
    )
    number = models.PositiveIntegerField(verbose_name="Номер")
    value = models.DecimalField(
        max_digits=28, decimal_places=8, null=True, blank=True, verbose_name="Значение"
    )
    data_state = models.CharField(
        max_length=10, choices=DATA_STATES, default="value", verbose_name="Состояние данных"
    )
    unit = models.CharField(max_length=100, verbose_name="Единица измерения")
    numerator = models.DecimalField(
        max_digits=28, decimal_places=8, null=True, blank=True, verbose_name="Числитель"
    )
    denominator = models.DecimalField(
        max_digits=28, decimal_places=8, null=True, blank=True, verbose_name="Знаменатель"
    )
    base = models.CharField(max_length=300, blank=True, verbose_name="База расчёта")
    publication = models.ForeignKey(
        Publication, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Публикация"
    )
    publication_date = models.DateField(null=True, blank=True, verbose_name="Дата публикации")
    provenance = models.JSONField(default=dict, blank=True, verbose_name="Происхождение данных")
    method = models.CharField(
        max_length=20,
        choices=[("auto", "Автоматически"), ("manual", "Вручную"), ("gpt", "Через GPT")],
        verbose_name="Способ получения",
    )
    methodology = models.ForeignKey(
        Methodology, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Методика"
    )
    status = models.CharField(
        max_length=15, choices=STATUS, default="pending", verbose_name="Статус"
    )
    issues = models.JSONField(default=list, blank=True, verbose_name="Замечания")
    content_hash = models.CharField(max_length=64, verbose_name="Контрольная сумма содержимого")
    created_at = models.DateTimeField(default=timezone.now, verbose_name="Дата создания")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Автор",
    )
    reason = models.TextField(blank=True, verbose_name="Причина")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["observation", "number"], name="unique_observation_version"
            ),
            models.CheckConstraint(
                condition=(
                    Q(data_state="value", value__isnull=False)
                    | Q(data_state__in=["missing", "na"], value__isnull=True)
                ),
                name="observation_value_state_consistent",
            ),
        ]
        ordering = ["-number"]
        verbose_name = "Версия наблюдения"
        verbose_name_plural = "Версии наблюдений"

    def __str__(self):
        return f"{self.observation} v{self.number}"


class ManualCorrection(models.Model):
    def unit_conflict(self, version):
        """A numeric correction is expressed in the units of its original version."""
        return self.data_state == "value" and self.based_on.unit != version.unit

    observation = models.ForeignKey(
        Observation, on_delete=models.PROTECT, related_name="corrections", verbose_name="Наблюдение"
    )
    based_on = models.ForeignKey(
        ObservationVersion, on_delete=models.PROTECT, verbose_name="Исходная версия"
    )
    value = models.DecimalField(
        max_digits=28, decimal_places=8, null=True, blank=True, verbose_name="Значение"
    )
    data_state = models.CharField(
        max_length=10, choices=DATA_STATES, default="value", verbose_name="Состояние данных"
    )
    reason = models.TextField("Обоснование")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Автор"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    active = models.BooleanField(default=True, verbose_name="Действует")
    conflict = models.BooleanField(default=False, verbose_name="Расхождение")
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата решения")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Решение принял",
    )
    resolution = models.TextField(blank=True, verbose_name="Обоснование решения")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["observation"], condition=Q(active=True), name="one_active_correction"
            ),
            models.CheckConstraint(
                condition=(
                    Q(data_state="value", value__isnull=False)
                    | Q(data_state__in=["missing", "na"], value__isnull=True)
                ),
                name="correction_value_state_consistent",
            ),
        ]
        verbose_name = "Ручная поправка"
        verbose_name_plural = "Ручные поправки"

    def __str__(self):
        return f"Поправка № {self.pk} к наблюдению № {self.observation_id}"


class ImportBatch(models.Model):
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Подтвердил импорт",
    )
    file = models.FileField(upload_to="imports/%Y/%m/", blank=True, verbose_name="Файл")
    checksum = models.CharField(max_length=64, blank=True, verbose_name="Контрольная сумма")
    kind = models.CharField(max_length=30, default="registry", verbose_name="Тип")
    source = models.ForeignKey(
        Source, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Источник"
    )
    publication = models.ForeignKey(
        Publication, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Публикация"
    )
    preview = models.JSONField(default=dict, verbose_name="Предпросмотр")
    status = models.CharField(
        max_length=20,
        default="preview",
        choices=[
            ("parsing", "Ожидает разбора"),
            ("applying", "Ожидает записи"),
            ("preview", "Предварительный просмотр"),
            ("confirmed", "Импортировано"),
            ("error", "Ошибка"),
        ],
        verbose_name="Статус",
    )
    result = models.JSONField(default=dict, blank=True, verbose_name="Результат")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Автор",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата подтверждения")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Импорт"
        verbose_name_plural = "Импорты"
        permissions = [
            ("download_source_files", "Просмотр строк импорта и скачивание исходных файлов"),
        ]

    def __str__(self):
        return f"Импорт № {self.pk} · {self.get_status_display()}"


class ImportPreviewPage(models.Model):
    batch = models.ForeignKey(
        ImportBatch, related_name="pages", on_delete=models.CASCADE, verbose_name="Импорт"
    )
    number = models.PositiveIntegerField("Страница")
    rows = models.JSONField("Строки")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "number"], name="preview_page_number")
        ]
        verbose_name = "Страница предпросмотра"
        verbose_name_plural = "Страницы предпросмотра"


class LoadRun(models.Model):
    source = models.ForeignKey(
        Source, on_delete=models.PROTECT, related_name="runs", verbose_name="Источник"
    )
    status = models.CharField(
        max_length=20,
        default="queued",
        choices=[
            ("queued", "В очереди"),
            ("running", "Выполняется"),
            ("retry", "Повтор"),
            ("skipped", "Пропущено"),
            ("success", "Успешно"),
            ("error", "Ошибка"),
        ],
        verbose_name="Статус",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Инициатор",
    )
    trigger = models.CharField(max_length=30, default="manual", verbose_name="Основание запуска")
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name="Количество попыток")
    next_attempt_at = models.DateTimeField(default=timezone.now, verbose_name="Следующая попытка")
    lease_until = models.DateTimeField(null=True, blank=True, verbose_name="Срок выполнения")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    started_at = models.DateTimeField(null=True, blank=True, verbose_name="Начало работы")
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Окончание работы")
    log = models.TextField(blank=True, verbose_name="Журнал")
    result = models.JSONField(default=dict, blank=True, verbose_name="Результат")

    def __str__(self):
        return f"Загрузка № {self.pk} · {self.get_status_display()}"

    class Meta:
        indexes = [
            models.Index(
                fields=["next_attempt_at", "created_at"],
                condition=Q(status__in=["queued", "retry"]),
                name="load_ready_idx",
            ),
            models.Index(
                fields=["lease_until"], condition=Q(status="running"), name="load_expiry_idx"
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["source"],
                condition=Q(status__in=["queued", "running", "retry"]),
                name="one_active_source_run",
            )
        ]
        ordering = ["-created_at"]
        verbose_name = "Задание загрузки"
        verbose_name_plural = "Журнал загрузок"


class DataIssue(models.Model):
    resolved_at = models.DateTimeField("Дата решения", null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Решение принял",
    )

    def __str__(self):
        return f"{self.code} · {self.description[:80]}"

    code = models.CharField(max_length=150, verbose_name="Код")
    severity = models.CharField(max_length=20, default="warning", verbose_name="Важность")
    description = models.TextField(verbose_name="Описание")
    references = models.JSONField(default=list, verbose_name="Ссылки")
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Импорт"
    )
    indicator = models.ForeignKey(
        Indicator, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Показатель"
    )
    resolved = models.BooleanField(default=False, verbose_name="Решено")
    resolution = models.TextField(blank=True, verbose_name="Обоснование решения")

    class Meta:
        verbose_name = "Вопрос проверки"
        verbose_name_plural = "Вопросы проверки"


class ReportSnapshot(models.Model):
    def __str__(self):
        return f"{self.title} · № {self.pk}"

    title = models.CharField(max_length=300, verbose_name="Название")
    period_label = models.CharField(max_length=300, blank=True, verbose_name="Период")
    territory = models.CharField(max_length=150, blank=True, verbose_name="Территория")
    filters = models.JSONField(default=dict, verbose_name="Фильтры")
    snapshot = models.JSONField(default=dict, verbose_name="Снимок данных")
    docx_file = models.FileField(
        upload_to="reports/%Y/%m/", blank=True, verbose_name="Документ Word"
    )
    xlsx_file = models.FileField(upload_to="reports/%Y/%m/", blank=True, verbose_name="Книга Excel")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Автор",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Версия отчёта"
        verbose_name_plural = "Версии отчётов"
