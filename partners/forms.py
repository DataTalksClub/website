"""Studio form parsing; validation rules live in ``partners.services``."""

from django import forms

from .services import CODE_MAX_LENGTH

_DATETIME_FORMATS = ["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"]


class PartnerCodeForm(forms.Form):
    partner_name = forms.CharField(max_length=200)
    code = forms.CharField(max_length=CODE_MAX_LENGTH, required=False)
    destination = forms.CharField(max_length=500)
    expires_at = forms.DateTimeField(input_formats=_DATETIME_FORMATS)
    max_redemptions = forms.IntegerField(required=False, min_value=1)
    email_domain = forms.CharField(max_length=253, required=False)

    def __init__(self, *args, editing=False, **kwargs):
        super().__init__(*args, **kwargs)
        if editing:
            del self.fields["code"]

    def first_errors(self) -> dict[str, str]:
        return {field: str(errors[0]) for field, errors in self.errors.items()}
