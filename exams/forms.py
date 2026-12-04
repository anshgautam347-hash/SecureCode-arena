import unicodedata

from django import forms


class PinForm(forms.Form):
    """Step 1: the game PIN, like Kahoot."""

    pin = forms.CharField(
        label="Game PIN", max_length=12, strip=True,
        widget=forms.TextInput(attrs={"autofocus": True, "inputmode": "numeric", "autocomplete": "off",
                                      "placeholder": "Game PIN", "class": "pin-input", "pattern": "[0-9 ]*"}),
    )

    def clean_pin(self):
        pin = "".join(self.cleaned_data["pin"].split())
        if not pin.isdigit():
            raise forms.ValidationError("The game PIN is a number.")
        return pin


NICKNAME_MIN, NICKNAME_MAX = 2, 20
FORBIDDEN_NICKNAME_CHARS = set('<>&"`')


class NicknameForm(forms.Form):
    """Step 2: a nickname that is unique within the game."""

    nickname = forms.CharField(
        label="Nickname", max_length=60, strip=True,
        widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "off", "placeholder": "Nickname",
                                      "class": "pin-input", "spellcheck": "false"}),
        help_text=f"{NICKNAME_MIN} to {NICKNAME_MAX} characters. Everyone in the game sees it.",
    )

    def clean_nickname(self):
        name = unicodedata.normalize("NFKC", self.cleaned_data["nickname"])
        name = " ".join(name.split())          # collapse runs of spaces (and tabs) into single spaces
        if not NICKNAME_MIN <= len(name) <= NICKNAME_MAX:
            raise forms.ValidationError(f"Use {NICKNAME_MIN} to {NICKNAME_MAX} characters.")
        if not name.isprintable() or FORBIDDEN_NICKNAME_CHARS & set(name):
            raise forms.ValidationError('Please avoid special characters such as < > & " `.')
        return name


class StartExamForm(forms.Form):
    accept = forms.BooleanField(
        required=True,
        label="I have read the monitoring notice and I agree to take this exam under these conditions.",
        error_messages={"required": "You must accept the monitoring notice to start."},
    )
