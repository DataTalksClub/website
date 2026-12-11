"""Drop the removed entrance-questionnaire answers (intake 2955fb98).

0002 copied the useful value (the ``what`` bio) into an empty profile bio;
nothing reads these columns anymore, so the table goes entirely.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("onboarding", "0002_entrance_bio_to_profile")]

    operations = [migrations.DeleteModel(name="EntranceAnswers")]
