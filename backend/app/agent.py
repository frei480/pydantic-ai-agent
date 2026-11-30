"""Агентский цикл: исследователь -> критик -> (уточнение поиска) -> писатель.

Пайплайн:
 1. RESEARCH-агент ищет по документации инструментами (ripgrep, чтение файлов)
    и выдаёт черновик фактов со ссылками файл:строка.
 2. CRITIC-агент оценивает, достаточно ли собранного для написания РАБОЧЕГО кода
    (структурированный вердикт). Если нет — перечисляет пробелы и конкретные
    поисковые запросы, RESEARCH продолжает цикл (до MAX_CRITIC_ROUNDS итераций).
 3. WRITER-агент пишет финальный ответ с рабочим кодом со списком источников.

Все фазы стримятся событиями для SSE.
"""

import asyncio
import copy
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from httpx2 import Response
from openai import AsyncOpenAI
from pydantic import BaseModel, Field
from pydantic_ai import (
    Agent,
    AgentRun,
    ModelRetry,
    ModelRequestNode,
    ModelSettings as PydanticModelSettings,
    RunContext,
    UsageLimits,
    messages as ai_messages,
)
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai_harness import Skills, SubAgent, SubAgents

from .config import (
    API_EXAMPLES_ROOT,
    CHARS_PER_TOKEN,
    CRITIC_MODEL_NAME,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DOCS_ROOT,
    AGENT_REQUEST_LIMIT,
    MAX_AGENT_RESPONSE_TOKENS,
    MAX_CRITIC_RESPONSE_TOKENS,
    MAX_CRITIC_ROUNDS,
    MODEL_NAME,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OPENAI_MAX_RETRIES,
    RAW_CRITIC_MODEL,
)
from .doc_catalog import (
    SUPPORTED_PRODUCTS,
    search_indexed_pages as search_indexed_doc_pages,
    search_doc_topics as search_index_topics,
)
from .llm_errors import capture_llm_requests
from .llm_messages import merge_system_messages_in_requests
from .api_examples import read_api_example as read_api_example_source
from .api_examples import search_api_examples as search_api_example_sources
from .doc_tools import (
    ToolOutputBudget,
    count_lines,
    estimate_tokens,
    find_relevant_heading_line,
    read_lines,
    rel_display,
    ripgrep_search,
    safe_resolve,
)
from .model import AdminPrompts, AdminSubAgent, AgentAdminConfig
from .skill_workspace import SkillWorkspaceBackend

@dataclass(frozen=True)
class ModelSettings:
    provider: str
    model: str
    api_key: str
    base_url: str | None
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_agent_response_tokens: int = MAX_AGENT_RESPONSE_TOKENS
    max_critic_response_tokens: int = MAX_CRITIC_RESPONSE_TOKENS


_model_settings = ModelSettings(
    provider="openai",
    model=MODEL_NAME,
    api_key=OPENAI_API_KEY,
    base_url=OPENAI_BASE_URL,
    context_window_tokens=DEFAULT_CONTEXT_WINDOW_TOKENS,
    max_agent_response_tokens=MAX_AGENT_RESPONSE_TOKENS,
    max_critic_response_tokens=MAX_CRITIC_RESPONSE_TOKENS,
)


def current_model_settings() -> ModelSettings:
    return _model_settings


def configure_model(settings: ModelSettings) -> None:
    global _model_settings
    _model_settings = settings


# -------------------------------------------------------------------
# Инструкции
# -------------------------------------------------------------------

RESEARCH_INSTRUCTIONS = """Ты — агент-исследователь API-документации (T-FLEX CAD / T-FLEX DOCs Open API, C#).
Корпус: тысячи markdown-файлов в каталогах документации. Сначала выбери продукт:
T-FLEX CAD (геометрия и CAD-документы) или T-FLEX DOCs (макросы, справочники,
параметры, связи, процессы). Начни с list_dir("."): в корне могут находиться
отдельные подкаталоги продуктов. Не смешивай их API; если задача затрагивает оба,
ищи и подтверждай сведения отдельно в каждом каталоге. Индекс и поисковый индекс
находятся внутри каталога выбранного продукта, а не обязательно в корне DOCS_ROOT.

Твоя задача: найти документацию, необходимую, чтобы написать РАБОЧИЙ код под вопрос пользователя.

Правила работы:
1. Сформулируй сценарий как «объект/контекст + действие» и определи, какая часть API
   нужна. Для T-FLEX DOCs это может быть контекст макроса, справочник/объект, параметры,
   связи, жизненный цикл объекта, ServerConnection, UI, стадии/подписи, отчёты или
   процессы. Это подсказки для выбора направления поиска, а не подтверждение API.
   Если нужный раздел или конкретные страницы не очевидны, вызови search_doc_topics
   с коротким описанием задачи и продуктом (TFlexDOCs API или TFlexCAD API), чтобы
   найти подходящие страницы в иерархии index.md до полнотекстового поиска.
   ОБЯЗАТЕЛЬНО вызывай search_indexed_pages до чтения файлов, если пользователь
   спрашивает о точном имени API типа, свойства или метода (например, ServerConnection),
   даже если search_doc_topics уже нашёл страницу этого типа. Иначе ты найдёшь описание
   API, но можешь пропустить пример использования на другой странице с общим названием.
   Также вызывай search_indexed_pages, если названия страниц не отражают сценарий или
   search_doc_topics нашёл только страницу типа/члена API без подходящего примера.
   Поиск идёт по полным текстам страниц index.md, ключевым словам и заголовкам и
   возвращает выдержки с номерами строк. Используй их, чтобы найти примеры, затем
   читай полный источник и профильную страницу API для проверки сигнатур и ограничений.
2. Осмотри выбранный каталог через list_dir. Для T-FLEX DOCs прочитай из index.md
   только оглавление — первые 106 строк через `read_file(path, line_limit=106)`; для
   навигации по пространствам имён и типам используй search_doc_topics, который
   проходит ссылки в таблицах каталога. Индексы других продуктов могут иметь другую структуру:
   сначала вызови file_info и не читай большие index.md/search.md целиком. Для поиска
   нужных страниц предпочитай search_docs по содержимому. Для остальных файлов
   вызывай file_info/read_file только для точного
   пути, ранее возвращённого list_dir или search_docs. Не угадывай имя файла по теме,
   особенно для файлов с GUID-именами. Пути инструментов и glob указывай относительно
   корня документации, без начального «/». Для search_docs задай glob выбранного
   каталога, например
   "**/TFlexDOCs API/**/*.md" или "**/TFlexCAD API/**/*.md", чтобы не смешивать результаты.
   Если нужно понять общую структуру T-FLEX DOCs Open API или связи между его типами,
   найди через search_docs страницу "T-FLEX DOCs Open API — диаграмма объектов" и
   прочитай её: Markdown-страница содержит ссылку на исходную SVG-диаграмму и текстовое
   описание групп и связей. Используй её для навигации по API, но подтверждай детали
   конкретных типов и членов в профильных страницах документации.
3. Начни с терминов задачи; затем ищи точные имена типов/членов, синонимы и связанные
   типы из найденных примеров. Избегай широких коротких запросов (например, только
   "rtf"): они находят нерелевантные страницы. Для RTF-параметров T-FLEX DOCs ищи
   точные термины `RtfHtmlManager`, `IsRtfString` и `RichEditDocumentServer`,
   затем читай найденный пример обработки параметров. Для точных имён и сигнатур
   используй literal=true при необходимости. При literal=true вся строка ищется
   буквально: `|` не означает ИЛИ. Для альтернатив используй отдельные запросы
   или regex с literal=false. Если выдача поиска неполная, продолжай
   с указанного offset или сужай запросы и glob; не делай вывод по первым совпадениям
   общего поиска.
4. Каждое утверждение о реальном API подтверждай чтением документации выбранного
   продукта через read_file. Если search_docs вернул номер строки, читай фрагмент
   вокруг этого места (например, задай start_line немного раньше найденной строки),
   а не только начало файла. Проверяй класс/тип, пространство имён, точное имя члена,
   параметры, возвращаемый тип и нужную перегрузку. Ищи также требования к состоянию
   объекта, правам на редактирование, сохранению/отмене и порядку вызовов, когда они
   относятся к сценарию. Примеры помогают понять сценарий, но не заменяют проверку
   API-члена в документации.
5. Если пользователь спрашивает, как выполнить задачу, профильное руководство с
   конкретным примером является допустимым источником описания сценария: цитируй
   пример и не продолжай поиск только ради повторного подтверждения каждого вызова.
   Отдельные страницы API нужны, когда пользователь спрашивает точную сигнатуру,
   перегрузку или тип, либо когда пример неоднозначен. Не выдавай имена из
   поискового индекса за подтверждение и явно отмечай неизвестные детали.
6. Перед чтением найденного файла вызывай file_info; большие файлы читай частями через
   start_line/line_limit. Если инструмент сообщает, что путь не найден, не повторяй
   тот же путь и не подбирай имя наугад: вернись к list_dir/search_docs. Если найти
   файл не удалось, укажи это в ПРОБЕЛАХ. Выбирай самый простой сценарий, который
   полностью решает задачу.
7. Не повторяй уже выполненный поиск или чтение того же фрагмента. Если нужный пример
   найден и прочитан, зафиксируй факты и заверши исследование; не переходи к случайным
   типам с общими совпадениями и не продолжай поиск ради полноты всей подсистемы.
   Если вызван read_file(path) без start_line для релевантного найденного документа,
   инструмент может вернуть фрагмент вокруг наиболее подходящего заголовка.

В конце хода ОБЯЗАТЕЛЬНО выдай черновик ровно в таком формате:
ФАКТЫ: (маркированный список подтверждённых фактов, каждый со ссылкой файл:строка)
ЕДИНИЦЫ API: (классы/методы/свойства/перечисления с найденными сигнатурами)
ПРОБЕЛЫ: (что осталось неизвестным/неподтверждённым)

Отвечай на языке пользователя (по умолчанию — русский).
"""

DOMAIN_DELEGATION_INSTRUCTIONS = """Для предметного исследования используй делегирование:
выбирай субагента из списка доступных ниже по его специализации и описанию. Если сценарий
затрагивает несколько предметных областей, раздели его на узкие подзадачи и делегируй
каждую подходящему субагенту. Попроси вернуть только проверенные факты со ссылками
`файл:строка`, точные сигнатуры и существенные пробелы. Не проси субагента писать
финальный ответ или предполагать неподтверждённое. Используй его результат как источник
для собственного исследования и проверки, а не как замену проверке документации.
"""

DOCS_SPECIALIST_INSTRUCTIONS = """Ты — субагент-исследователь T-FLEX DOCs Open API.
Работай только с продуктом TFlexDOCs API; не смешивай его с T-FLEX CAD. Выполни
узкую задачу родительского исследователя. Используй search_doc_topics для навигации.
Если задача содержит точное имя API-типа или члена, обязательно вызови
search_indexed_pages до чтения страницы этого типа: так можно найти применяющие API
примеры на страницах с общими названиями. Затем используй search_docs, file_info и
read_file для проверки конкретных сведений. Ищи только нужные страницы и читай их;
возвращай факты с точными ссылками файл:строка,
сигнатуры членов и существенные пробелы. Не пиши код решения и не делай выводов за
пределами документации.
"""

API_EXAMPLES_INSTRUCTIONS = """\
Если задача относится к T-FLEX DOCs и для неё может быть полезен один из четырёх
поставляемых примеров, после обязательного поиска search_indexed_pages для точного
имени API найди сценарий через search_api_examples, затем при необходимости прочитай
небольшой фрагмент через read_api_example. Эти исходники —
иллюстрации реализации, а не авторитетная спецификация: сверяй существенные члены API
с документацией TFlexDOCs API и указывай в ответе отдельно документацию и пример.
Не используй пример как доказательство совместимости с другой версией API. Если каталог
примеров не подключён или совпадений нет, продолжай поиск по документации.
"""

CAD_SPECIALIST_INSTRUCTIONS = """Ты — субагент-исследователь T-FLEX CAD Open API.
Работай только с продуктом TFlexCAD API; не смешивай его с T-FLEX DOCs. Выполни
узкую задачу родительского исследователя. Используй search_doc_topics для навигации.
Если задача содержит точное имя API-типа или члена, обязательно вызови
search_indexed_pages до чтения страницы этого типа: так можно найти применяющие API
примеры на страницах с общими названиями. Затем используй search_docs, file_info и
read_file для проверки конкретных сведений. Ищи только нужные страницы и читай их;
возвращай факты с точными ссылками файл:строка,
сигнатуры членов и существенные пробелы. Не пиши код решения и не делай выводов за
пределами документации.
"""

CAD_DOCUMENT_SPECIALIST_INSTRUCTIONS = CAD_SPECIALIST_INSTRUCTIONS + """\
Сосредоточься на объекте Document, жизненном цикле документа и типовых сценариях
управления им: открытие, получение объектов, создание, изменение, удаление, сохранение
и закрытие. Найди профильное руководство и соответствующий пример из каталога T-FLEX
CAD, затем проверь точные члены API, если пример их не подтверждает или задача требует
точную сигнатуру. Не предполагай, что документ уже открыт, что изменения сохранены или
что вызов безопасен без проверки предусловий.
"""

CAD_2D_SPECIALIST_INSTRUCTIONS = CAD_SPECIALIST_INSTRUCTIONS + """\
Сосредоточься на 2D-модели: узлах, линиях построения, линиях изображения, размерах,
тексте, видах, фрагментах и оформлении. Для построения найди профильный пример нужного
типа; проверь последовательность создания связанных объектов и документный блок
изменений, когда сценарий меняет документ. Не подменяй один вид геометрии другим и не
выводи сигнатуры конструкторов из названий типов.
"""

CAD_3D_SPECIALIST_INSTRUCTIONS = CAD_SPECIALIST_INSTRUCTIONS + """\
Сосредоточься на 3D-модели: узлах, профилях, путях, рабочих поверхностях и плоскостях,
операциях, фрагментах и преобразованиях. Отличай объекты дерева модели от
геометрических данных, создаваемых при регенерации. Найди профильный пример для
операции пользователя и проверь зависимости, входные типы и порядок построения по
документации; не выводи их из диаграмм классов.
"""

CRITIC_INSTRUCTIONS = """Ты — практичный технический критик результата исследования документации API.
Тебе дан вопрос пользователя и черновик фактов, найденных агентом-исследователем.

Определи, достаточно ли фактов именно для ответа на вопрос пользователя, а не для
исчерпывающего описания всей подсистемы API. Учитывай масштаб задачи: для небольшого
примера не требуй деталей полного сценария приложения.

Ставь is_sufficient=true, если основную задачу можно объяснить и дать полезный код
на основе подтверждённых фактов, даже если второстепенные детали неизвестны. Не требуй
обязательно описывать получение документа, транзакции, владельцев объектов, зависимости
или перечисления — проверяй их только когда они действительно нужны для запрошенного
сценария. Не считай отсутствие ссылки у второстепенного факта блокирующим пробелом.

Ставь is_sufficient=false только при существенном пробеле, из-за которого ответ или
ключевая часть кода с высокой вероятностью окажется неверной либо неприменимой, или при
противоречии в найденных фактах. В этом случае перечисли в missing_info только такие
существенные пробелы и предложи 1-3 точных поисковых запроса в search_queries.
Не проси дополнительные поиски «на всякий случай». Если детали несущественны, отметь
неопределённость в comments и разреши писателю явно оговорить её в ответе.

Проверь, что факты взяты из каталога нужного продукта и что ключевые члены API
подтверждены документацией, а не только поисковым индексом или шаблоном макроса.
Для операций изменения требуй подтверждения жизненного цикла только тогда, когда это
влияет на запрошенный сценарий. Если профильное руководство содержит прямой пример
запрошенной операции и ссылки на исходные строки, считай этого достаточным для
информационного ответа. Не требуй отдельной проверки каждой использованной функции;
уточняй только существенные неопределённости."""

WRITER_INSTRUCTIONS = """Ты — инженер-технический писатель. По вопросу пользователя и фактам,
собранным из документации API (в контексте), напиши ФИНАЛЬНЫЙ ответ:
- краткое объяснение, как задача решается средствами API;
- рабочий код или сценарий для выбранного продукта и языка, если он нужен для ответа;
- список источников: файл документации (путь:строка) для каждого ключевого факта.

Код должен использовать ТОЛЬКО классы/методы/свойства, подтверждённые фактами из контекста.
Если какой-то элемент кода не удалось подтвердить документацией — отметь это явно
предупреждением рядом с кодом. Не смешивай API T-FLEX CAD и T-FLEX DOCs; при необходимости
уточни, для какого продукта предназначен код. Для изменения объектов учитывай подтверждённые
документацией правила редактирования и сохранения. При написании кода для T-FLEX CAD
используй подходящий навык для документа, 2D или 3D; карту объектной модели используй
только для навигации. Руководства по поиску не являются источниками API. Инструменты
используй лишь для быстрой проверки отдельной детали.
Без длинных вступлений — сразу к делу. Отвечай на языке пользователя (по умолчанию русский)."""


def default_agent_admin_config() -> AgentAdminConfig:
    return AgentAdminConfig(
        prompts=AdminPrompts(
            researcher=RESEARCH_INSTRUCTIONS,
            delegation=DOMAIN_DELEGATION_INSTRUCTIONS,
            critic=CRITIC_INSTRUCTIONS,
            writer=WRITER_INSTRUCTIONS,
        ),
        subagents=[
            AdminSubAgent(
                name="tflex_docs_researcher",
                description="Исследует T-FLEX DOCs Open API, макросы и данные DOCs.",
                instructions=DOCS_SPECIALIST_INSTRUCTIONS,
            ),
            AdminSubAgent(
                name="tflex_cad_document_researcher",
                description=(
                    "Исследует T-FLEX CAD: открытие, получение объектов, создание, "
                    "изменение, сохранение и закрытие документа."
                ),
                instructions=CAD_DOCUMENT_SPECIALIST_INSTRUCTIONS,
            ),
            AdminSubAgent(
                name="tflex_cad_2d_researcher",
                description=(
                    "Исследует T-FLEX CAD 2D API: узлы, построения, линии изображения, "
                    "размеры, оформление и фрагменты."
                ),
                instructions=CAD_2D_SPECIALIST_INSTRUCTIONS,
            ),
            AdminSubAgent(
                name="tflex_cad_3d_researcher",
                description=(
                    "Исследует T-FLEX CAD 3D API: узлы, профили, пути, рабочие "
                    "поверхности, операции и преобразования."
                ),
                instructions=CAD_3D_SPECIALIST_INSTRUCTIONS,
            ),
            AdminSubAgent(
                name="tflex_docs_reference_importer",
                description=(
                    "Исследует импорт данных в справочники T-FLEX DOCs: схему, "
                    "параметры, значения и создание объектов."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на сценарии импорта из внешнего источника. "
                "Используй пример ImportReference как ориентир, но проверь типы и "
                "операции справочника в документации. Отделяй логику T-FLEX DOCs "
                "от OleDb/Excel/Access и требований конкретного окружения.",
            ),
            AdminSubAgent(
                name="tflex_docs_test_data_generator",
                description=(
                    "Исследует создание тестовых объектов справочников, параметров, "
                    "иерархий и связей T-FLEX DOCs."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на генерации объектов справочников и связей. "
                "Используй ReferenceObjectsGenerator только как пример; проверь "
                "сигнатуры, ограничения и жизненный цикл по документации. Отмечай "
                "обработку отмены, ошибок и частично созданных данных.",
            ),
            AdminSubAgent(
                name="tflex_docs_units_researcher",
                description=(
                    "Исследует единицы измерения и преобразование значений в "
                    "T-FLEX DOCs."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на поиске типов единиц, доступных единицах и "
                "преобразовании значения. Сверяй точные члены и единицы измерения "
                "аргументов по документации; отдельно учитывай владение и закрытие "
                "ServerConnection.",
            ),
            AdminSubAgent(
                name="tflex_docs_plugin_ui_researcher",
                description=(
                    "Исследует плагины T-FLEX DOCs, специальные справочники, "
                    "команды интерфейса и графические элементы."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на регистрации плагина и расширении UI. Используй "
                "Graphs как пример конкретного сценария, но сверяй контракты плагина, "
                "команд и представлений по документации. Разделяй API платформы и "
                "UI-фреймворк.",
            ),
            AdminSubAgent(
                name="tflex_docs_processes_researcher",
                description=(
                    "Исследует бизнес-процессы T-FLEX DOCs: задания, поручения, "
                    "маршруты согласования и переменные процессов."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на пространстве имён TFlex.DOCs.Model.Processes и "
                "страницах «Бизнес-процессы», «Задания», «Поручения, темы и задачи». "
                "Имена MacroProvider.BusinessProcesses, ProcessMailTask, MailTask и "
                "ProcessEventArgs — только подсказки для поиска: подтверди каждый "
                "тип и член в документации. Проверь, как получить и завершить задание "
                "процесса, прочитать или изменить переменные процесса и какой контекст "
                "выполнения (макрос в задании или независимо) требует сценарий.",
            ),
            AdminSubAgent(
                name="tflex_docs_events_researcher",
                description=(
                    "Исследует события T-FLEX DOCs: реакцию макроса на изменение "
                    "параметров и связей, завершение редактирования и события сервера."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на событиях и их аргументах: сначала определи "
                "тип события (изменение параметра, изменение связи, завершение "
                "редактирования свойств объекта, событие сервера) и контекст — какой "
                "объект изменился и какие аргументы переданы. Имена "
                "MacroContext.ModelChangedArgs и страницы «События», «Обработка "
                "событий», «Завершение изменения параметра объекта», «Изменение "
                "связи», «Завершение редактирования свойств объекта», «Событие "
                "сервера» — только подсказки для поиска: подтверди каждый тип "
                "аргумента и член в документации. Проверь структуру обработчика, "
                "момент срабатывания, доступность изменённых данных и правила "
                "изменения объектов внутри обработчика; не предполагай типы "
                "аргументов событий без подтверждения.",
            ),
            AdminSubAgent(
                name="tflex_docs_reports_researcher",
                description=(
                    "Исследует отчёты, экспорт данных и обмен данными T-FLEX DOCs: "
                    "генерацию отчётов, пользовательский генератор, экспорт grb и "
                    "работу с внешними форматами."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на страницах «Отчёты», «Отчёты (макросы)», "
                "«Пользовательский генератор отчётов», «Обмен данными», «Экспорт grb "
                "в другой формат» и «Работа с Microsoft Office». Имена "
                "MacroContext.GenerateReport и пространство TFlex.DOCs.Model."
                "DataExchange — только подсказки для поиска: подтверди сигнатуры в "
                "документации. Разделяй встроенные отчётные механизмы и пользовательскую "
                "обработку данных, уточняй обработку ошибок и пустых данных.",
            ),
            AdminSubAgent(
                name="tflex_docs_stages_signatures_researcher",
                description=(
                    "Исследует стадии и подписи объектов T-FLEX DOCs: смену стадии, "
                    "получение подписей, типы подписей и проверку статуса."
                ),
                instructions=DOCS_SPECIALIST_INSTRUCTIONS
                + "\nСосредоточься на стадиях и подписях: имена ReferenceObject."
                "ObjectStages, ReferenceObject.Signatures, ServerConnection.Stages, "
                "ServerConnection.SignatureTypes и ChangeStageObjects — только "
                "подсказки для поиска; подтверди точные сигнатуры и перегрузки в "
                "документации. Проверь, как получить список стадий и типов подписей, "
                "сменить стадию списка объектов и узнать, подписан ли объект.",
            ),
        ],
    )


_agent_admin_config = default_agent_admin_config()
_skill_root = Path(__file__).parent / "skills"


def configure_agent_admin_content(
    config: AgentAdminConfig, skill_root: Path
) -> None:
    global _agent_admin_config, _skill_root
    _agent_admin_config = config.model_copy(deep=True)
    _skill_root = skill_root.resolve()


def current_agent_admin_config() -> AgentAdminConfig:
    return _agent_admin_config.model_copy(deep=True)



class Critique(BaseModel):
    """Структурированный вердикт критика."""

    is_sufficient: bool = Field(description="Достаточно ли фактов для рабочего кода")
    missing_info: list[Annotated[str, Field(max_length=240)]] = Field(
        default_factory=list,
        max_length=5,
        description="Не более 5 существенных пробелов",
    )
    search_queries: list[Annotated[str, Field(max_length=240)]] = Field(
        default_factory=list,
        max_length=3,
        description="Не более 3 коротких поисковых запросов",
    )
    comments: str = Field(
        default="",
        max_length=500,
        description="Краткий вердикт для пользователя",
    )


def _response_token_limit(context_window_tokens: int, phase_limit: int) -> int:
    return max(256, min(phase_limit, context_window_tokens // 5))


# -------------------------------------------------------------------
# Модель
# -------------------------------------------------------------------


def _build_model(name: str, settings: ModelSettings | None = None) -> OpenAIChatModel:
    provider = _build_provider(settings)
    return OpenAIChatModel(name, provider=provider)


class _RetryTransientErrorsAsyncOpenAI(AsyncOpenAI):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # фиксируем kwargs каждого вызова create (для лога ошибок LLM);
        # asynccopy строит клоны with_options через self.__class__(...),
        # поэтому перехват включается и на клонах
        capture_llm_requests(self)
        # склейка system-сообщений в одно ведущее: строгие chat-шаблоны
        # (Qwen 3.x) отвечают 500 «System message must be at the beginning».
        # Порядок важен: склейка снаружи логирования, поэтому в снимке
        # последнего запроса оказывается ровно то тело, что уйдёт провайдеру.
        merge_system_messages_in_requests(self)

    def _should_retry(self, response: Response) -> bool:
        if response.status_code == 429:
            return response.headers.get("x-should-retry") == "true"
        return super()._should_retry(response)


def _build_provider(settings: ModelSettings | None = None) -> OpenAIProvider:
    settings = settings or current_model_settings()
    client = _RetryTransientErrorsAsyncOpenAI(
        api_key=settings.api_key or "sk-no-key",
        base_url=settings.base_url,
        max_retries=OPENAI_MAX_RETRIES,
    )
    return OpenAIProvider(openai_client=client)


async def probe_model() -> bool:
    settings = current_model_settings()
    provider = _build_provider(settings)
    try:
        response = await provider.client.chat.completions.create(
            model=settings.model,
            messages=[{"role": "user", "content": "Reply with exactly: HEALTH_OK"}],
            max_tokens=8,
            timeout=10,
        )
        return any(
            text and text.strip()
            for choice in response.choices or []
            for text in (
                getattr(choice.message, "content", None),
                getattr(choice.message, "reasoning_content", None),
            )
        )
    finally:
        await provider.client.close()


MODELS_LIST_TIMEOUT_SECONDS = 10.0
MODELS_LIST_MAX_PAGES = 50
_NOT_A_MODEL_LIST = "Провайдер вернул не список моделей. Проверьте API-адрес."


class ModelListError(Exception):
    """Провайдер ответил, но не списком моделей (например, HTML вместо JSON)."""


async def list_models(settings: ModelSettings) -> list[str]:
    """ID моделей, которые провайдер отдаёт по GET /models, — без повторов и по алфавиту.

    Соединение и статусы провайдера не перехватывает: маршрут переводит их в понятный текст.
    """
    provider = _build_provider(settings)
    try:
        client = provider.client.with_options(max_retries=0)
        ids: list[str] = []
        after: str | None = None
        for _ in range(MODELS_LIST_MAX_PAGES):
            try:
                page = await client.models.list(
                    timeout=MODELS_LIST_TIMEOUT_SECONDS,
                    extra_query={"after": after} if after else None,
                )
            except (AttributeError, ValueError) as exc:
                # SDK не смог разобрать ответ: HTML, текст, пустое тело, не-объект
                raise ModelListError(_NOT_A_MODEL_LIST) from exc
            items = getattr(page, "data", None)
            if not isinstance(items, list):
                raise ModelListError(_NOT_A_MODEL_LIST)
            # id — только непустая строка: число или список в этом поле не модель
            page_ids = [
                item_id
                for item in items
                if isinstance((item_id := getattr(item, "id", None)), str) and item_id
            ]
            if not page_ids:
                break
            ids.extend(page_ids)
            # следующая страница есть только при настоящем true: "false" строкой — не страница
            if getattr(page, "has_more", False) is not True:
                break
            last_id = getattr(page, "last_id", None)
            after = last_id if isinstance(last_id, str) and last_id else page_ids[-1]
        return sorted(dict.fromkeys(ids), key=str.lower)
    finally:
        await provider.client.close()


# -------------------------------------------------------------------
# Инструменты
# -------------------------------------------------------------------


def register_tools(
    agent: Agent, budget: ToolOutputBudget, rank_query: str = ""
) -> None:
    def duplicate_call() -> str:
        return "Этот поиск/фрагмент уже обработан. Используй предыдущий результат."

    def tool_limit_reached() -> str:
        return (
            "Достигнут лимит вызовов инструментов для этого запроса. "
            "Останови поиск и подготовь ответ по уже собранным фактам."
        )

    def path_error(error: ModelRetry) -> str:
        return (
            f"{error} Не повторяй этот путь. Сначала проверь реальные имена через "
            "list_dir или найди файл через search_docs."
        )

    @agent.tool_plain
    async def search_doc_topics(
        query: str, product: str = "TFlexDOCs API", limit: int = 10
    ) -> str:
        """Поиск страниц и доменов по иерархии index.md продукта.

        Используй, если неясно, какие разделы документации подходят к задаче.
        product: TFlexDOCs API или TFlexCAD API.
        query: короткое описание сценария или предметной области.
        limit: максимум релевантных ссылок (1–20).
        Возвращает полный путь до linked Markdown-страницы и её путь в оглавлении.
        """
        if not query.strip():
            raise ValueError("query не может быть пустым")
        if product not in SUPPORTED_PRODUCTS:
            raise ValueError(
                f"product должен быть одним из: {', '.join(SUPPORTED_PRODUCTS)}"
            )
        if not 1 <= limit <= 20:
            raise ValueError("limit должен быть от 1 до 20")
        key = ("doc_topics", query.strip(), product, limit)
        if budget.is_duplicate_call(key):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        topics, total = await asyncio.to_thread(
            search_index_topics, query, product, DOCS_ROOT, limit
        )
        if not topics:
            return budget.limit_metadata(
                f"В оглавлении {product} ({total} страниц) совпадений по теме нет. "
                "Попробуй синонимы или search_docs по содержимому."
            )
        lines = [
            f"- {topic.breadcrumb} — {product}/{topic.path}"
            for topic in topics
        ]
        return budget.limit_metadata(
            f"В оглавлении {product} найдено ссылок: {total}. "
            f"Релевантные страницы ({len(topics)}):\n" + "\n".join(lines),
            reserve_tokens=budget.read_token_limit + 512,
        )

    @agent.tool_plain
    async def search_indexed_pages(
        query: str, product: str = "TFlexDOCs API", limit: int = 10
    ) -> str:
        """Поиск по полным текстам страниц, перечисленных в index.md.

        Для точных имён API сначала найди вхождения и примеры этим инструментом, даже
        если search_doc_topics уже вернул страницу самого типа или метода.
        Используй также, если заголовки не раскрывают нужный сценарий.
        Ищет по содержимому, заголовкам и ключевым словам; возвращает выдержки с номерами строк.
        product: TFlexDOCs API или TFlexCAD API.
        query: короткое описание сценария или предметной области.
        limit: максимум страниц с выдержками (1–20).
        """
        if not query.strip():
            raise ValueError("query не может быть пустым")
        if product not in SUPPORTED_PRODUCTS:
            raise ValueError(
                f"product должен быть одним из: {', '.join(SUPPORTED_PRODUCTS)}"
            )
        if not 1 <= limit <= 20:
            raise ValueError("limit должен быть от 1 до 20")
        key = ("indexed_pages", query.strip(), product, limit)
        if budget.is_duplicate_call(key):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        results, total = await asyncio.to_thread(
            search_indexed_doc_pages, query, product, DOCS_ROOT, limit
        )
        if not results:
            return budget.limit_metadata(
                f"Полные тексты страниц index.md продукта {product} "
                f"({total} страниц) не содержат совпадений. "
                "Попробуй синонимы или search_docs по содержимому."
            )
        lines = [
            f"- {result.page.breadcrumb} — {product}/{result.page.path}\n"
            f"  Ключевые слова: {', '.join(result.page.keywords[:12])}\n"
            f"  Раздел: {result.section or 'вводная часть'}\n"
            f"  Вводный абзац: {result.page.intro}\n"
            f"  Совпадение, строки {result.excerpt_start_line}-"
            f"{result.excerpt_end_line}:\n{result.excerpt}"
            for result in results
        ]
        return budget.limit_metadata(
            f"В кэше index.md страниц: {total}. "
            f"Релевантные страницы ({len(results)}):\n" + "\n".join(lines),
            reserve_tokens=budget.read_token_limit + 512,
        )

    @agent.tool_plain
    async def search_api_examples(
        query: str, project: str = "", limit: int = 10
    ) -> str:
        """Поиск по исходникам четырёх примеров T-FLEX DOCs API.

        Используй как подсказку для поиска практического сценария; документация
        продукта остаётся источником подтверждения API.
        project: необязательное точное имя Graphs, ImportReference,
        ReferenceObjectsGenerator или UnitConverter.
        query: короткое имя API или описание сценария.
        limit: максимум совпадающих строк (1–20).
        Возвращает путь относительно каталога примеров, номер строки и фрагмент.
        """
        if not query.strip():
            raise ValueError("query не может быть пустым")
        if not 1 <= limit <= 20:
            raise ValueError("limit должен быть от 1 до 20")
        key = ("api_examples_search", query.strip(), project, limit)
        if budget.is_duplicate_call(key):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        try:
            results = await asyncio.to_thread(
                search_api_example_sources,
                query,
                API_EXAMPLES_ROOT,
                project,
                limit,
            )
        except FileNotFoundError:
            return budget.limit_metadata(
                "Каталог примеров T-FLEX DOCs API не подключён. "
                "Продолжай исследование по документации."
            )
        if not results:
            return budget.limit_metadata(
                "В исходниках примеров T-FLEX DOCs API совпадений нет. "
                "Продолжай поиск по документации."
            )
        lines = [f"{path}:{line_no}: {line}" for path, line_no, line in results]
        return budget.limit_metadata(
            "Совпадения в примерах (не замена документации):\n" + "\n".join(lines)
        )

    @agent.tool_plain
    async def read_api_example(
        path: str, start_line: int = 1, line_limit: int = 80
    ) -> str:
        """Чтение ограниченного фрагмента C# исходника из примера.

        path: путь из результата search_api_examples.
        start_line: первая строка (начиная с 1).
        line_limit: число строк (1–120).
        """
        if not path.strip():
            raise ValueError("path не может быть пустым")
        key = ("api_example_read", path, start_line, line_limit)
        if budget.is_duplicate_call(key):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        try:
            text, first, last, total = await asyncio.to_thread(
                read_api_example_source,
                path,
                API_EXAMPLES_ROOT,
                start_line,
                line_limit,
            )
        except FileNotFoundError:
            return budget.limit_metadata(
                f"Исходник примера не найден: {path}. "
                "Продолжай проверку по документации."
            )
        return budget.limit_metadata(
            f"{path}, строки {first}–{last} из {total} "
            "(пример, сверяй API с документацией):\n{text}",
            reserve_tokens=budget.read_token_limit + 512,
        )

    @agent.tool_plain
    async def search_docs(
        pattern: str,
        glob: str = "",
        literal: bool = False,
        case_sensitive: bool = False,
        offset: int = 0,
    ) -> str:
        """Полнотекстовый поиск ripgrep по всей документации.

        pattern: regex или текст (при literal=true). Ищет по содержимому файлов.
        glob: необязательный фильтр имён файлов, например "*.md".
        Результаты ранжируются по исходному вопросу пользователя.
        offset: номер совпадения, с которого начать выдачу; используй значение
        из подсказки, если результаты поиска усечены.
        Возвращает совпадения в формате путь:строка:текст.
        """
        if not pattern.strip():
            raise ValueError("pattern не может быть пустым")
        if offset < 0:
            raise ValueError("offset не может быть отрицательным")
        key = (
            "search",
            pattern.strip(),
            glob.strip(),
            literal,
            case_sensitive,
            offset,
        )
        if budget.is_duplicate_call(key):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        results, has_more = await ripgrep_search(
            pattern.strip(),
            glob=glob.strip() or None,
            literal=literal,
            case_sensitive=case_sensitive,
            rank_query=rank_query,
            offset=offset,
        )
        if not results:
            return budget.limit_metadata(
                "Больше совпадений нет с указанного offset. Попробуй другие "
                "ключевые слова, literal=true или более узкий glob."
                if offset
                else "Совпадений не найдено. Попробуй другие ключевые слова, "
                "literal=true или поиск без glob."
            )
        lines = [f"{path}:{n}: {text}" for path, n, text in results]
        end_offset = offset + len(lines)
        header = (
            f"Совпадения по релевантности {offset + 1}–{end_offset}:"
            if rank_query.strip()
            else f"Совпадения {offset + 1}–{end_offset}:"
        )
        if has_more:
            header += (
                f" выдача неполная; продолжи тем же запросом с offset={end_offset}."
            )
        return budget.limit_metadata(header + "\n" + "\n".join(lines))

    @agent.tool_plain
    async def list_dir(path: str) -> str:
        """Листинг каталога документации. Корень — «» или «.»."""
        try:
            p = safe_resolve(path)
        except ModelRetry as exc:
            return path_error(exc)
        if budget.is_duplicate_call(("list_dir", p)):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        if not p.is_dir():
            raise ValueError(f"{rel_display(p)} — не каталог")
        entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        hidden = [e for e in entries if e.name.startswith(".")]
        visible = [e for e in entries if not e.name.startswith(".")]
        cap = 200
        out = [f"Каталог «{rel_display(p) or '.'}»: записей {len(visible)}"]
        for e in visible[:cap]:
            if e.is_dir():
                out.append(f"[DIR] {e.name}/")
            else:
                out.append(f"{e.name} ({e.stat().st_size} байт)")
        if len(visible) > cap:
            out.append(
                f"…показаны первые {cap} из {len(visible)}. В каталогах тысячи файлов "
                "с GUID-именами — используй search_docs по содержимому."
            )
        if hidden:
            out.append(f"Служебные скрытые: {[e.name for e in hidden]}")
        return budget.limit_metadata(
            "\n".join(out),
            reserve_tokens=budget.read_token_limit + 512,
        )

    @agent.tool_plain
    async def file_info(path: str) -> str:
        """Оценка объёма файла: байты, строки, примерные токены и доля от
        контекстного окна. Вызывай ПЕРЕД чтением больших файлов."""
        try:
            p = safe_resolve(path)
        except ModelRetry as exc:
            return path_error(exc)
        if budget.is_duplicate_call(("file_info", p)):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        if not p.is_file():
            raise ValueError(f"{rel_display(p)} — не файл")
        size = p.stat().st_size
        line_count = await count_lines(p)
        context_window_tokens = budget.context_window_tokens
        tokens = estimate_tokens("x" * size)
        share = tokens / context_window_tokens * 100 if context_window_tokens else 0
        warnings: list[str] = []
        if tokens > context_window_tokens * 0.5:
            warnings.append(
                "ФАЙЛ КРУПНЫЙ: чтение целиком переполнит контекстное окно — "
                "читай частями: read_file(path, start_line, line_limit)."
            )
        elif tokens > context_window_tokens * 0.2:
            warnings.append("Файл крупный — лучше читать по частям.")
        return budget.limit_metadata(
            f"Файл «{rel_display(p)}»: {size} байт, {line_count} строк, "
            f"примерно {tokens} токенов (~{share:.1f}% от контекстного окна). "
            + (" ".join(warnings) if warnings else "")
        )

    @agent.tool_plain
    async def read_file(path: str, start_line: int = 1, line_limit: int = 0) -> str:
        """Чтение файла документации.

        line_limit=0 — попытка прочитать файл ЦЕЛИКОМ (полное чтение); если файл не
        влезает в бюджет контекста — вернётся первая порция с подсказкой продолжения
        (остаток читай через read_file(path, start_line=...)). line_limit>0 читает
        не более line_limit строк с позиции start_line.
        """
        try:
            p = safe_resolve(path)
        except ModelRetry as exc:
            return path_error(exc)
        if budget.is_duplicate_call(("read_file", p, start_line, line_limit)):
            return duplicate_call()
        if not budget.allow_tool_call():
            return tool_limit_reached()
        if not p.is_file():
            raise ValueError(f"{rel_display(p)} — не файл")
        token_budget = budget.read_token_limit
        if token_budget <= 0:
            return budget.limit("Бюджет контекста поиска исчерпан; продолжай по уже найденным фактам.")
        if start_line == 1 and line_limit <= 0 and rank_query.strip():
            relevant_line = await asyncio.to_thread(
                find_relevant_heading_line, p, rank_query
            )
            if relevant_line is not None:
                start_line = relevant_line
        text, start, end, total = await read_lines(
            p,
            start_line=start_line,
            line_limit=line_limit or None,
            token_budget=token_budget,
        )
        header = f"«{rel_display(p)}», строки {start}–{end} из {total}:"
        if end < total and (line_limit <= 0 or start_line > 1):
            header += (
                f" ПОРЦИЯ УСЕЧЕНА по бюджету контекста. Продолжай: read_file(«{path}», "
                f"start_line={end + 1}) или прочти отдельные смысловые фрагменты."
            )
        return budget.limit(header + "\n" + text)


# -------------------------------------------------------------------
# Стриминг хода агента
# -------------------------------------------------------------------


async def _stream_text[DepsT, OutputT](
    node: ModelRequestNode[DepsT, OutputT], run: AgentRun[DepsT, OutputT]
) -> AsyncIterator[str]:
    """Дельты текста из узла модельного запроса (pydantic-ai v2)."""
    async with node.stream(run.ctx) as stream:
        async for event in stream:
            if isinstance(event, ai_messages.PartStartEvent) and isinstance(
                event.part, ai_messages.TextPart
            ):
                yield event.part.content
            elif isinstance(event, ai_messages.PartDeltaEvent) and isinstance(
                event.delta, ai_messages.TextPartDelta
            ):
                yield event.delta.content_delta


class TurnResult:
    def __init__(self) -> None:
        self.output: str = ""
        self.messages_json: bytes = b""


@dataclass(frozen=True)
class ActivityEvent:
    kind: Literal["tool", "agent", "skill"]
    detail: str
    agent_name: str | None = None
    task: str | None = None
    skill_name: str | None = None


def _activity_from_tool_call(part: ai_messages.ToolCallPart) -> ActivityEvent:
    arguments = part.args_as_dict()

    if part.tool_name == "delegate_task":
        agent_name = arguments.get("agent_name")
        task = arguments.get("task")
        if isinstance(agent_name, str) and agent_name:
            return ActivityEvent(
                "agent",
                agent_name,
                agent_name=agent_name,
                task=task if isinstance(task, str) else None,
            )

    if part.tool_name == "load_capability":
        skill_name = arguments.get("id")
        if isinstance(skill_name, str) and skill_name:
            return ActivityEvent("skill", skill_name, skill_name=skill_name)

    return ActivityEvent(
        "tool", f"{part.tool_name}({str(part.args)[:160]})"
    )


async def _stream_child_skill_loads(
    ctx: RunContext[None],
    events: AsyncIterable[ai_messages.AgentStreamEvent],
    activity_events: list[tuple[str, str]],
) -> None:
    pending: dict[str, str] = {}
    async for event in events:
        if isinstance(event, ai_messages.FunctionToolCallEvent):
            activity = _activity_from_tool_call(event.part)
            if activity.kind == "skill" and activity.skill_name:
                pending[event.part.tool_call_id] = activity.skill_name
        elif isinstance(event, ai_messages.FunctionToolResultEvent):
            skill_name = pending.pop(event.part.tool_call_id, None)
            if skill_name and event.part.outcome == "success":
                agent_name = ctx.agent.name if ctx.agent and ctx.agent.name else "субагент"
                activity_events.append((agent_name, skill_name))


async def _iter_agent_turn(
    agent: Agent,
    prompt: str,
    history: list[ModelMessage] | None,
    usage_limits: UsageLimits,
) -> AsyncIterator[
    tuple[Literal["text"], str]
    | tuple[Literal["activity"], ActivityEvent]
    | tuple[Literal["result"], TurnResult]
]:
    """Один ход агента: события (text|tool|result); в конце ('messages', json)."""
    result = TurnResult()
    pending_skill_loads: dict[str, ActivityEvent] = {}
    pending_delegations: dict[str, str] = {}
    active_delegations: list[str] = []
    async with agent.iter(
        user_prompt=prompt,
        message_history=history,
        usage_limits=usage_limits,
    ) as run:
        async for node in run:
            if Agent.is_model_request_node(node):
                async for delta in _stream_text(node, run):
                    result.output += delta
                    yield ("text", delta)
            elif Agent.is_call_tools_node(node):
                async with node.stream(run.ctx) as event_stream:
                    async for event in event_stream:
                        if isinstance(event, ai_messages.FunctionToolCallEvent):
                            activity = _activity_from_tool_call(event.part)
                            if activity.kind == "skill":
                                pending_skill_loads[event.part.tool_call_id] = activity
                            else:
                                if activity.kind == "agent" and activity.agent_name:
                                    pending_delegations[event.part.tool_call_id] = (
                                        activity.agent_name
                                    )
                                    active_delegations.append(activity.agent_name)
                                yield ("activity", activity)
                        elif isinstance(event, ai_messages.FunctionToolResultEvent):
                            activity = pending_skill_loads.pop(event.part.tool_call_id, None)
                            if activity and event.part.outcome == "success":
                                if len(active_delegations) == 1:
                                    activity = ActivityEvent(
                                        activity.kind,
                                        activity.detail,
                                        agent_name=active_delegations[0],
                                        skill_name=activity.skill_name,
                                    )
                                yield ("activity", activity)
                            delegated_agent = pending_delegations.pop(
                                event.part.tool_call_id, None
                            )
                            if delegated_agent in active_delegations:
                                active_delegations.remove(delegated_agent)
        run_result = run.result
        if run_result is None:
            raise RuntimeError("ход агента не завершился результатом")
        all_msgs = run_result.all_messages()
        result.messages_json = ModelMessagesTypeAdapter.dump_json(all_msgs)
        result.output = result.output or _output_of(all_msgs)
    yield ("result", result)


def _is_user_prompt_message(message: ModelMessage) -> bool:
    return getattr(message, "kind", None) == "request" and any(
        getattr(part, "part_kind", None) == "user-prompt"
        for part in getattr(message, "parts", ())
    )


def _fit_context(
    history: list[ModelMessage] | None,
    prompt: str,
    instructions: str,
    max_input_tokens: int,
) -> tuple[list[ModelMessage] | None, str, bool, bool]:
    messages = list(history or [])
    dropped_history = False

    def input_tokens() -> int:
        serialized = ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8")
        return estimate_tokens(serialized + instructions + prompt)

    while messages and input_tokens() > max_input_tokens:
        prompt_starts = [
            index for index, message in enumerate(messages) if _is_user_prompt_message(message)
        ]
        if len(prompt_starts) > 1:
            messages = messages[prompt_starts[1] :]
        else:
            messages = []
        dropped_history = True

    prompt_truncated = False
    if input_tokens() > max_input_tokens:
        serialized = ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8")
        marker = "\n[Текст сокращён по лимиту контекста.]"
        available_chars = max(
            0,
            int(max_input_tokens * CHARS_PER_TOKEN)
            - len(serialized)
            - len(instructions)
            - 1,
        )
        prompt = prompt[: max(0, available_chars - len(marker))] + marker[:available_chars]
        prompt_truncated = True

    return messages or None, prompt, dropped_history, prompt_truncated


def _output_of(messages: list[ModelMessage]) -> str:
    """Текст последнего сообщения модели (черновик хода)."""
    for msg in reversed(messages):
        if getattr(msg, "parts", None):
            for part in reversed(msg.parts):
                if part.__class__.__name__ == "TextPart":
                    return str(getattr(part, "content", "")) or ""
    return ""


# -------------------------------------------------------------------
# Пайплайн
# -------------------------------------------------------------------


async def run_pipeline(
    user_text: str, history_json: str
) -> AsyncIterator[dict[str, object]]:
    """Агентский цикл. Генератор событий для SSE; последнее событие — «final»."""
    settings = current_model_settings()
    admin_config = current_agent_admin_config()
    research_instructions = (
        admin_config.prompts.researcher
        + "\n"
        + admin_config.prompts.delegation
        + "\n\nДоступные субагенты:\n"
        + "\n".join(
            f"- {subagent.name}: {subagent.description}"
            for subagent in admin_config.subagents
        )
        + "\n\n"
        + API_EXAMPLES_INSTRUCTIONS
    )
    critic_instructions = admin_config.prompts.critic
    writer_instructions = admin_config.prompts.writer
    context_window_tokens = settings.context_window_tokens
    response_tokens = _response_token_limit(
        context_window_tokens, settings.max_agent_response_tokens
    )
    critic_response_tokens = _response_token_limit(
        context_window_tokens, settings.max_critic_response_tokens
    )
    input_tokens = context_window_tokens - response_tokens - context_window_tokens // 10
    research_input_tokens = input_tokens - context_window_tokens // 4
    tool_budget = ToolOutputBudget(context_window_tokens)
    usage_limits = UsageLimits(request_limit=AGENT_REQUEST_LIMIT)
    model_settings: PydanticModelSettings = {"max_tokens": response_tokens}
    critic_model_settings: PydanticModelSettings = {
        "max_tokens": critic_response_tokens
    }
    child_skill_loads: list[tuple[str, str]] = []

    async def stream_child_events(
        ctx: RunContext[None],
        events: AsyncIterable[ai_messages.AgentStreamEvent],
    ) -> None:
        await _stream_child_skill_loads(ctx, events, child_skill_loads)
    base_history: list[ModelMessage] = []
    if history_json:
        base_history = ModelMessagesTypeAdapter.validate_json(history_json)

    delegated_agents = []
    for subagent_config in admin_config.subagents:
        capabilities = (
            [
                Skills(
                    ".",
                    workspace=SkillWorkspaceBackend(_skill_root),
                )
            ]
            if subagent_config.skills_enabled
            else []
        )
        subagent = Agent(
            _build_model(settings.model, settings),
            name=subagent_config.name,
            instructions=(
                subagent_config.instructions
                + "\n\n"
                + API_EXAMPLES_INSTRUCTIONS
            ),
            model_settings=model_settings,
            capabilities=capabilities,
            retries=2,
        )
        register_tools(subagent, tool_budget, rank_query=user_text)
        delegated_agents.append(
            SubAgent(
                agent=subagent,
                description=subagent_config.description,
                usage_limits=UsageLimits(request_limit=12),
                max_calls=1,
            )
        )
    specialist_delegation = SubAgents(
        agents=delegated_agents,
        forward_usage=True,
        max_depth=2,
        event_stream_handler=stream_child_events,
    )
    researcher = Agent(
        _build_model(settings.model, settings),
        instructions=research_instructions,
        model_settings=model_settings,
        capabilities=[
            Skills(
                ".",
                workspace=SkillWorkspaceBackend(_skill_root),
            ),
            specialist_delegation,
        ],
        retries=2,
    )
    register_tools(researcher, tool_budget, rank_query=user_text)
    critic = Agent(
        _build_model(RAW_CRITIC_MODEL and CRITIC_MODEL_NAME or settings.model, settings),
        instructions=critic_instructions,
        model_settings=critic_model_settings,
        output_type=Critique,
        retries=2,
    )
    writer = Agent(
        _build_model(settings.model, settings),
        instructions=writer_instructions,
        model_settings=model_settings,
        capabilities=[
            Skills(
                ".",
                workspace=SkillWorkspaceBackend(_skill_root),
            )
        ],
        retries=2,
    )
    register_tools(writer, tool_budget, rank_query=user_text)

    prompt = user_text
    draft = ""
    research_history: list[ModelMessage] | None = base_history or None
    research_messages_json = b""
    round_no = 1

    for round_no in range(1, MAX_CRITIC_ROUNDS + 1):
        # --- фаза: исследование ---
        yield {"type": "phase", "phase": "research", "round": round_no}
        research_history, prompt, dropped, truncated = _fit_context(
            research_history, prompt, research_instructions, research_input_tokens
        )
        if dropped:
            yield {
                "type": "warning",
                "message": "Старая история чата сокращена, чтобы вместить запрос в окно контекста модели.",
            }
        if truncated:
            yield {
                "type": "warning",
                "message": "Текст запроса сокращён, чтобы вместить его в окно контекста модели.",
            }
        tool_events: list[str] = []
        child_skill_load_start = len(child_skill_loads)
        reported_child_skills: set[tuple[str, str]] = set()
        async for kind, payload in _iter_agent_turn(
            researcher, prompt, research_history, usage_limits
        ):
            if kind == "text" and isinstance(payload, str):
                yield {"type": "draft", "text": payload}
            elif kind == "activity" and isinstance(payload, ActivityEvent):
                tool_events.append(payload.detail)
                if payload.kind == "agent":
                    yield {
                        "type": "agent",
                        "agent_name": payload.agent_name,
                        "task": payload.task,
                        "phase": "research",
                    }
                elif payload.kind == "skill":
                    if payload.agent_name and payload.skill_name:
                        reported_child_skills.add(
                            (payload.agent_name, payload.skill_name)
                        )
                    yield {
                        "type": "skill",
                        "skill_name": payload.skill_name,
                        "agent_name": payload.agent_name,
                        "phase": "research",
                    }
                else:
                    yield {"type": "tool", "detail": payload.detail}
            elif kind == "result":
                assert isinstance(payload, TurnResult)
                draft = payload.output
                research_messages_json = payload.messages_json
        for agent_name, skill_name in child_skill_loads[child_skill_load_start:]:
            if (agent_name, skill_name) in reported_child_skills:
                continue
            yield {
                "type": "skill",
                "skill_name": skill_name,
                "agent_name": agent_name,
                "phase": "research",
            }
        research_history = (
            ModelMessagesTypeAdapter.validate_json(research_messages_json)
            if research_messages_json
            else research_history
        )

        # --- фаза: критика ---
        yield {"type": "phase", "phase": "critique", "round": round_no}
        critique_input = f"Вопрос пользователя:\n{user_text}\n\nЧерновик фактов:\n{draft}"
        if tool_events:
            critique_input += "\n\nВыполненные поиска:\n" + "\n".join(tool_events[-12:])
        _, critique_input, _, truncated = _fit_context(
            None, critique_input, critic_instructions, input_tokens
        )
        if truncated:
            yield {
                "type": "warning",
                "message": "Материалы для проверки сокращены по лимиту контекста модели.",
            }
        critique_res = await critic.run(critique_input, usage_limits=usage_limits)
        critique: Critique = critique_res.output
        yield {
            "type": "critique",
            "sufficient": critique.is_sufficient,
            "comments": critique.comments,
            "missing": critique.missing_info[:8],
            "round": round_no,
        }
        if critique.is_sufficient:
            break

        feedback = (
            "Критик отметил пробелы в исследовании. Продолжи поиск и устраняй их.\n"
            "Текущий черновик фактов:\n"
            + draft
            + "\nНедостающая информация:\n- "
            + "\n- ".join(critique.missing_info[:10] or ["уточнить детали API"])
            + "\nПредложенные поисковые запросы:\n- "
            + "\n- ".join(critique.search_queries[:5] or [])
            + "\nЗатем снова выдай черновик в прежнем формате "
            "(ФАКТЫ / ЕДИНЦЫ API / ПРОБЕЛЫ)."
        )
        prompt = feedback
        yield {"type": "phase", "phase": "refine", "round": round_no}

    # --- фаза: писатель ---
    yield {"type": "phase", "phase": "write", "round": round_no}
    writer_prompt = (
        f"Напиши финальный ответ на вопрос пользователя:\n{user_text}\n\n"
        f"Собранные факты из документации:\n{draft}"
    )
    research_history, writer_prompt, dropped, truncated = _fit_context(
        research_history, writer_prompt, writer_instructions, research_input_tokens
    )
    if dropped:
        yield {
            "type": "warning",
            "message": "Старая история чата сокращена для подготовки ответа в пределах окна контекста.",
        }
    if truncated:
        yield {
            "type": "warning",
            "message": "Часть материалов ответа сокращена по лимиту контекста.",
        }
    acc: list[str] = []
    writer_all: list[ModelMessage] = []
    writer_skill_loads: dict[str, ActivityEvent] = {}
    async with writer.iter(
        user_prompt=writer_prompt,
        message_history=research_history,
        usage_limits=usage_limits,
    ) as wrun:
        async for node in wrun:
            if Agent.is_model_request_node(node):
                async for delta in _stream_text(node, wrun):
                    acc.append(delta)
                    yield {"type": "text", "text": delta}
            elif Agent.is_call_tools_node(node):
                async with node.stream(wrun.ctx) as event_stream:
                    async for event in event_stream:
                        if isinstance(event, ai_messages.FunctionToolCallEvent):
                            activity = _activity_from_tool_call(event.part)
                            if activity.kind == "skill":
                                writer_skill_loads[event.part.tool_call_id] = activity
                            else:
                                yield {
                                    "type": "agent" if activity.kind == "agent" else "tool",
                                    "agent_name": activity.agent_name,
                                    "task": activity.task,
                                    "detail": activity.detail,
                                    "phase": "write",
                                }
                        elif isinstance(event, ai_messages.FunctionToolResultEvent):
                            activity = writer_skill_loads.pop(event.part.tool_call_id, None)
                            if activity and event.part.outcome == "success":
                                yield {
                                    "type": "skill",
                                    "skill_name": activity.skill_name,
                                    "phase": "write",
                                }
        if wrun.result is None:
            raise RuntimeError("писатель не завершился результатом")
        writer_all = list(wrun.result.all_messages())

    writer_prefix_len = len(research_history) if research_history else 0
    writer_new = writer_all[writer_prefix_len:] if len(writer_all) > writer_prefix_len else []

    # Сохраняем только историю, которая поместилась в текущее окно модели.
    full_history = list(research_history or [])
    full_history.extend(writer_new)
    history_out = ModelMessagesTypeAdapter.dump_json(full_history).decode("utf-8")

    yield {
        "type": "final",
        "text": "".join(acc),
        "history_json": history_out,
    }
