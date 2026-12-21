"""Client-side MLOps Maturity Scan tool page (/tools/mlops-maturity-scan/).

All 18 questions, scoring and result rendering run in the visitor's browser.
No answers are ever sent to or stored on the server; the static explanatory
sections (answer block, maturity levels, FAQ and course CTA) are server-rendered
HTML so the page stays readable with JavaScript disabled.
"""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

SCAN_PUBLIC_PATH = "/tools/mlops-maturity-scan/"
SCAN_CANONICAL_URL = f"https://datatalks.club{SCAN_PUBLIC_PATH}"
SCAN_UTM_QUERY = "utm_source=datatalks&utm_medium=tool&utm_campaign=mlops-maturity-scan"
MLOPS_COURSE_PATH = "/courses/mlops-zoomcamp"
MLOPS_REGISTRATION_BASE_URL = "https://datatalks.club/courses/register/mlops-zoomcamp/"
MLOPS_CTA_URL = f"{MLOPS_REGISTRATION_BASE_URL}?{SCAN_UTM_QUERY}"

SCAN_AREAS: tuple[dict[str, Any], ...] = (
    {
        "id": "experiment-tracking",
        "number": 1,
        "title": "Experiment tracking",
        "module_label": "Module 2: Experiment Tracking and Model Management",
        "module_url": "/courses/mlops-zoomcamp/02-experiment-tracking",
        "gap_text": (
            "Without consistent tracking, parameters, metrics and artifacts stay scattered across "
            "notebooks or memory, making past results hard to reproduce or compare. "
            "Next step: log every training run automatically—parameters, metrics and "
            "model artifacts—in a tracking server such as MLflow."
        ),
        "questions": (
            {
                "id": "q1_1",
                "prompt": "When you train a model, where do the parameters and metrics go?",
                "options": (
                    (0, "Into the notebook or a spreadsheet, if anywhere."),
                    (1, "Logged by hand into a tracking tool for the runs I remember to log."),
                    (
                        2,
                        "Every run is logged automatically with parameters, metrics and artifacts.",
                    ),
                ),
            },
            {
                "id": "q1_2",
                "prompt": (
                    "Can you find the exact model, data and code behind a result "
                    "from three months ago?"
                ),
                "options": (
                    (0, "No, I would have to retrain and hope."),
                    (1, "Yes for the important runs, if I kept notes."),
                    (2, "Yes, any run — the tracking tool holds the full record."),
                ),
            },
            {
                "id": "q1_3",
                "prompt": "How do you compare two model versions before picking one?",
                "options": (
                    (0, "By the metric I remember or re-run manually."),
                    (1, "Side by side in a notebook."),
                    (2, "In the tracking tool, on the same recorded metrics."),
                ),
            },
        ),
    },
    {
        "id": "model-registry",
        "number": 2,
        "title": "Model management and registry",
        "module_label": "Module 2: Experiment Tracking and Model Management",
        "module_url": "/courses/mlops-zoomcamp/02-experiment-tracking",
        "gap_text": (
            "When production models live as ad-hoc files or hand-copied artifacts, approvals and "
            "rollbacks depend on whoever remembers which file is current. "
            "Next step: register approved models in a model registry with version tags or aliases "
            "and load the production version from the registry in your serving code."
        ),
        "questions": (
            {
                "id": "q2_1",
                "prompt": "When a model is approved for production, how is that recorded?",
                "options": (
                    (0, 'It is the file someone calls "final".'),
                    (1, "A naming convention or a folder for production models."),
                    (2, "A model registry, with versions and a stage or alias for production."),
                ),
            },
            {
                "id": "q2_2",
                "prompt": "How does the serving code get the production model?",
                "options": (
                    (0, "A file copied or uploaded by hand."),
                    (1, "A script pulls a known file from storage."),
                    (2, "It loads the current production version from the registry."),
                ),
            },
            {
                "id": "q2_3",
                "prompt": "Can you roll back to the previous model version?",
                "options": (
                    (0, "Only if someone kept a copy."),
                    (1, "Yes, by restoring a stored file manually."),
                    (2, "Yes, by switching the registry stage or alias back."),
                ),
            },
        ),
    },
    {
        "id": "orchestration",
        "number": 3,
        "title": "Pipelines and orchestration",
        "module_label": "Module 3: Orchestration and ML Pipelines",
        "module_url": "/courses/mlops-zoomcamp/03-orchestration",
        "gap_text": (
            "Running notebooks or scripts by hand makes retraining slow and fragile, and leaves "
            "data preparation hard to repeat for earlier windows. "
            "Next step: turn your training notebook into a parameterized Python pipeline run by a "
            "workflow orchestrator with schedules, retries and backfill support."
        ),
        "questions": (
            {
                "id": "q3_1",
                "prompt": "How does a training run happen?",
                "options": (
                    (0, "I run the notebook or script by hand, cell by cell or step by step."),
                    (1, "One script runs the whole training end to end."),
                    (2, "An orchestrated pipeline runs the steps, with retries and a run history."),
                ),
            },
            {
                "id": "q3_2",
                "prompt": "How does retraining happen when new data arrives?",
                "options": (
                    (0, "Someone notices and starts it manually."),
                    (1, "A scheduled job runs the training script."),
                    (
                        2,
                        "The pipeline is scheduled or triggered, parameterized by the data window, "
                        "and can backfill.",
                    ),
                ),
            },
            {
                "id": "q3_3",
                "prompt": "Is the data each model trained on recorded and reproducible?",
                "options": (
                    (0, "The data is whatever was in the folder at the time."),
                    (1, "The dataset is saved, but preparing it is a manual step."),
                    (
                        2,
                        "Data preparation is a pipeline step, so the same input gives "
                        "the same dataset.",
                    ),
                ),
            },
        ),
    },
    {
        "id": "deployment",
        "number": 4,
        "title": "Deployment",
        "module_label": "Module 4: Model Deployment",
        "module_url": "/courses/mlops-zoomcamp/04-deployment",
        "gap_text": (
            "Manual exports, hand-configured services and ad-hoc checks make every release risky "
            "and hard to repeat across environments. "
            "Next step: package your model as a containerized web service, batch scoring "
            "job or streaming deployment that loads from the registry and runs automated "
            "checks before serving."
        ),
        "questions": (
            {
                "id": "q4_1",
                "prompt": "How does a model get into production?",
                "options": (
                    (0, "Manual steps: export, copy, restart."),
                    (1, "A deployment script someone runs."),
                    (2, "A pipeline deploys it, the same way every time."),
                ),
            },
            {
                "id": "q4_2",
                "prompt": "How is the model served?",
                "options": (
                    (0, "It is not really served — predictions are made by hand or in a notebook."),
                    (1, "A web service, batch job or stream, set up manually."),
                    (
                        2,
                        "A containerized service, batch or streaming deployment, "
                        "created by the pipeline.",
                    ),
                ),
            },
            {
                "id": "q4_3",
                "prompt": "Before a new version serves traffic, what checks run?",
                "options": (
                    (0, "Someone tries it and looks at the output."),
                    (1, "A manual test request against a test copy."),
                    (2, "Automated tests run as part of the deployment."),
                ),
            },
        ),
    },
    {
        "id": "monitoring",
        "number": 5,
        "title": "Monitoring",
        "module_label": "Module 5: Model Monitoring",
        "module_url": "/courses/mlops-zoomcamp/05-monitoring",
        "gap_text": (
            "Without scheduled monitoring, data drift and silent model degradation go unnoticed "
            "until users report bad predictions, and outputs cannot be traced to a model version. "
            "Next step: compute data quality and drift metrics on a schedule against a "
            "reference dataset—for example with Evidently and Grafana dashboards—and "
            "log predictions with their model version."
        ),
        "questions": (
            {
                "id": "q5_1",
                "prompt": "After deployment, how do you know the model still works?",
                "options": (
                    (0, "Users complain, or nobody knows."),
                    (1, "Someone checks predictions or dashboards now and then."),
                    (
                        2,
                        "Data quality and model performance are calculated on a schedule, "
                        "with dashboards.",
                    ),
                ),
            },
            {
                "id": "q5_2",
                "prompt": "What happens when input data starts to drift?",
                "options": (
                    (0, "Nothing detects it."),
                    (1, "It shows up when results look wrong and someone investigates."),
                    (
                        2,
                        "Drift metrics are computed against a reference dataset and "
                        "reviewed or alerted on.",
                    ),
                ),
            },
            {
                "id": "q5_3",
                "prompt": "Are predictions logged so a bad output can be traced?",
                "options": (
                    (0, "No."),
                    (1, "Partly — logs exist but are hard to connect to a model version."),
                    (2, "Yes, predictions are stored with the model version that made them."),
                ),
            },
        ),
    },
    {
        "id": "ci-cd-iac",
        "number": 6,
        "title": "Testing, CI/CD and infrastructure",
        "module_label": "Module 6: Best Practices",
        "module_url": "/courses/mlops-zoomcamp/06-best-practices",
        "gap_text": (
            "When tests are run by hand and cloud resources are clicked together in a console, "
            "regressions slip into releases and environments drift apart. "
            "Next step: add unit and integration tests in CI, automate builds and releases with "
            "CI/CD, and define your infrastructure as code."
        ),
        "questions": (
            {
                "id": "q6_1",
                "prompt": "What runs when you change the model code?",
                "options": (
                    (0, "Nothing automatic."),
                    (1, "Tests exist and I run them by hand."),
                    (2, "CI runs unit and integration tests on every change."),
                ),
            },
            {
                "id": "q6_2",
                "prompt": "How is a release delivered?",
                "options": (
                    (0, "By hand, following steps in someone's head."),
                    (1, "A script or a checklist."),
                    (2, "A CD pipeline builds, tests and deploys the release."),
                ),
            },
            {
                "id": "q6_3",
                "prompt": "How is the infrastructure (servers, storage, queues) created?",
                "options": (
                    (0, "Clicked together in a console."),
                    (1, "Partly scripted, partly manual."),
                    (2, "Infrastructure as code, applied by a pipeline."),
                ),
            },
        ),
    },
)

SCAN_LEVELS: tuple[dict[str, Any], ...] = (
    {
        "level": 0,
        "name": "Manual",
        "score_range": "0–9 points",
        "min_score": 0,
        "max_score": 9,
        "summary": (
            "Everything is done by hand: training, deployment and checks depend on a person "
            "remembering the steps. This is Google's level 0 and the normal starting point."
        ),
        "next_step": "Get one training run fully scripted and tracked — areas 1 and 3 first.",
    },
    {
        "level": 1,
        "name": "Pipeline automation",
        "score_range": "10–18 points",
        "min_score": 10,
        "max_score": 18,
        "summary": (
            "Training is a pipeline, experiments are tracked, and the registry holds the "
            "production model. Deployment is still partly manual."
        ),
        "next_step": "Automate the path from registry to production (area 4).",
    },
    {
        "level": 2,
        "name": "CI/CD automation",
        "score_range": "19–27 points",
        "min_score": 19,
        "max_score": 27,
        "summary": (
            "Changes are tested and released by pipelines; the infrastructure is code. "
            "What usually lags here is monitoring (area 5)."
        ),
        "next_step": "Add scheduled monitoring with drift checks.",
    },
    {
        "level": 3,
        "name": "Full automation",
        "score_range": "28–36 points",
        "min_score": 28,
        "max_score": 36,
        "summary": (
            "Monitoring feeds back into retraining, releases are routine, and a rollback is "
            "a switch, not a project."
        ),
        "next_step": (
            "Keep the loop honest — review the gap list below, because a level 3 total with "
            "one weak area is that area's level in practice."
        ),
    },
)

SCAN_FAQ: tuple[dict[str, str], ...] = (
    {
        "question": "How long does the MLOps maturity scan take?",
        "answer": (
            "About three minutes. There are 18 multiple-choice questions across six areas, and "
            "you can adjust any answer before or after viewing your result."
        ),
    },
    {
        "question": "Are my answers stored or sent to a server?",
        "answer": (
            "No. All questions, scoring and results run locally in your browser and no answers "
            "ever leave your device. If optional analytics are enabled, only an anonymous "
            "completion count carrying the level reached (0 to 3) is recorded, "
            "with no answers attached."
        ),
    },
    {
        "question": "What are the four MLOps maturity levels based on?",
        "answer": (
            "The levels follow Google's published MLOps maturity model (Levels 0 to 2), extended "
            "with Level 3 for the automated monitoring-to-retraining loop. The six areas map "
            "directly to the free MLOps Zoomcamp syllabus."
        ),
    },
    {
        "question": "What should I do if I get a low score?",
        "answer": (
            "Start with the single lowest-scoring area in your result rather than trying to "
            "automate everything at once. Each gap links to the matching MLOps Zoomcamp module "
            "so you can work through it hands-on at your own pace."
        ),
    },
)


def _client_payload() -> dict[str, Any]:
    return {
        "areas": [
            {
                "id": area["id"],
                "number": area["number"],
                "title": area["title"],
                "moduleLabel": area["module_label"],
                "moduleUrl": area["module_url"],
                "gapText": area["gap_text"],
                "questionIds": [q["id"] for q in area["questions"]],
            }
            for area in SCAN_AREAS
        ],
        "levels": [
            {
                "level": item["level"],
                "name": item["name"],
                "scoreRange": item["score_range"],
                "minScore": item["min_score"],
                "maxScore": item["max_score"],
                "summary": item["summary"],
                "nextStep": item["next_step"],
            }
            for item in SCAN_LEVELS
        ],
        "totalQuestions": sum(len(area["questions"]) for area in SCAN_AREAS),
        "maxScore": sum(len(area["questions"]) * 2 for area in SCAN_AREAS),
    }


@require_safe
def mlops_maturity_scan(request: HttpRequest) -> HttpResponse:
    context: dict[str, Any] = {
        "seo_title": "MLOps Maturity Scan: Check Your MLOps Level (0–3) — DataTalks.Club",
        "seo_description": (
            "Answer 18 short questions across six MLOps areas to find your maturity level "
            "(Level 0 to Level 3) and map each gap to the matching free MLOps Zoomcamp module."
        ),
        "canonical_url": SCAN_CANONICAL_URL,
        "scan_areas": SCAN_AREAS,
        "scan_levels": SCAN_LEVELS,
        "scan_faq": SCAN_FAQ,
        "scan_client_data": _client_payload(),
        "mlops_cta_url": MLOPS_CTA_URL,
        "mlops_course_path": MLOPS_COURSE_PATH,
        "total_questions": sum(len(area["questions"]) for area in SCAN_AREAS),
        "result_cta_attrs": {"data-mlops-scan-cta": "result"},
        "bottom_cta_attrs": {"data-mlops-scan-cta": "bottom"},
    }
    return render(request, "core/mlops_maturity_scan.html", context)
