"""The title and summary rules every project card follows."""

from django.test import SimpleTestCase

from courses.services.project_titles import (
    clean_title,
    humanize_repo_name,
    summary_problems,
    title_case,
    title_problems,
)


class TitleRulesTests(SimpleTestCase):
    def test_a_good_title_passes(self):
        self.assertEqual(title_problems("Bank Customer Churn Prediction"), [])
        self.assertEqual(title_problems("RAG Assistant for Kubernetes Docs"), [])

    def test_titles_that_name_the_course_path_or_owner_fail(self):
        for title in (
            "ML Zoomcamp Capstone Project",
            "Midterm Churn Model",
            "Homework Solutions Week",
            "Project 1 Taxi Analysis",
            "Tree Main Pipeline",
            "Churn_Prediction Model",
            "Churn Prediction by Janedoe",
        ):
            with self.subTest(title=title):
                self.assertTrue(title_problems(title, owner="janedoe"))

    def test_word_count_length_and_case_are_enforced(self):
        self.assertTrue(title_problems("Churn"))
        self.assertTrue(title_problems("A Very Long Title With Far Too Many Words Here"))
        self.assertTrue(title_problems("bank customer churn prediction"))
        self.assertTrue(title_problems("Machine Learning"))  # says nothing

    def test_title_case_keeps_acronyms_and_small_words(self):
        self.assertEqual(
            title_case("rag assistant for nyc taxi data"), "RAG Assistant for NYC Taxi Data"
        )
        self.assertEqual(title_case("co2 emissions with xgboost"), "CO2 Emissions with XGBoost")


class CleanTitleTests(SimpleTestCase):
    def test_a_course_suffix_and_subtitle_are_dropped(self):
        self.assertEqual(
            clean_title("CDR Telecom Big Data Platform — Data Engineering Zoomcamp Project"),
            "CDR Telecom Big Data Platform",
        )
        self.assertEqual(
            clean_title("Smart Meters in London: End-to-End Data Engineering Pipeline"),
            "Smart Meters in London",
        )
        self.assertEqual(
            clean_title("Capstone Project (Mlops-Zoomcamp) - House Price Prediction"),
            "House Price Prediction",
        )

    def test_a_slug_like_heading_is_humanised_or_refused(self):
        self.assertEqual(
            clean_title("customer conversion rate prediction"),
            "Customer Conversion Rate Prediction",
        )
        self.assertEqual(clean_title("MidtermProjectMLZoomcamp"), "")
        self.assertEqual(clean_title("de-zoomcamp"), "")


class HumanizeRepoNameTests(SimpleTestCase):
    def test_splits_separators_and_camel_case_and_drops_course_tokens(self):
        self.assertEqual(humanize_repo_name("ml-zoomcamp-churnPrediction-2025"), "Churn Prediction")
        self.assertEqual(humanize_repo_name("nyc-taxi-data-pipeline"), "NYC Taxi Data Pipeline")
        self.assertEqual(
            humanize_repo_name("Ai_fake_news_detection_project"), "AI Fake News Detection"
        )
        self.assertEqual(
            humanize_repo_name("newCarsCO2EmissionsPoland"), "New Cars CO2 Emissions Poland"
        )

    def test_a_name_that_is_only_the_course_gives_nothing(self):
        for name in (
            "mlzoomcamp",
            "Midterm-Project",
            "ml_zoomcamp_capstone2",
            "data-engineering-zoomcamp-project",
        ):
            with self.subTest(name=name):
                self.assertEqual(humanize_repo_name(name), "")


class SummaryRulesTests(SimpleTestCase):
    def test_a_factual_line_passes(self):
        self.assertEqual(
            summary_problems("Streaming pipeline for city bike trips with Kafka and dbt"), []
        )

    def test_assessment_language_fails(self):
        for summary in (
            "ML Zoomcamp midterm (21, pass) with no README documentation.",
            "Passing DE capstone behind a title-only README.",
            "Fork of the course repo submitted as a midterm",
            "Earned a certificate with this pipeline",
            "Complete coursework for the course",
            "Peer review found missing tests",
        ):
            with self.subTest(summary=summary):
                self.assertTrue(summary_problems(summary))

    def test_subject_matter_that_shares_a_word_passes(self):
        self.assertEqual(summary_problems("Credit scoring model for loan applicants"), [])
        self.assertEqual(summary_problems("Sentiment classifier for IMDB movie reviews"), [])

    def test_length_and_personal_data_fail(self):
        self.assertTrue(summary_problems("x" * 121))
        self.assertTrue(summary_problems("Pipeline by jane@example.com"))
        self.assertTrue(summary_problems("Pipeline maintained by @janedoe"))
        self.assertTrue(summary_problems("Janedoe's weather pipeline", owner="janedoe"))
