from decimal import Decimal, InvalidOperation

from django import forms

from apps.documents.models import ApprovalRule


class ApprovalRuleForm(forms.ModelForm):
    amount_min = forms.CharField(
        label="Сумма от, ₽",
        required=False,
        widget=forms.NumberInput(attrs={"min": "0", "step": "0.01", "inputmode": "decimal"}),
    )
    amount_max = forms.CharField(
        label="Сумма до, ₽",
        required=False,
        widget=forms.NumberInput(attrs={"min": "0", "step": "0.01", "inputmode": "decimal"}),
    )
    counterparty_inn = forms.CharField(
        label="ИНН контрагента",
        required=False,
        max_length=12,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "off"}),
    )
    counterparty_kpp = forms.CharField(
        label="КПП контрагента",
        required=False,
        max_length=9,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "off"}),
    )

    class Meta:
        model = ApprovalRule
        fields = ("name", "interval_minutes")
        labels = {
            "name": "Название правила",
            "interval_minutes": "Проверять документы",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        criteria = self.instance.criteria or {}
        for field in ("amount_min", "amount_max", "counterparty_inn", "counterparty_kpp"):
            self.fields[field].initial = criteria.get(field, "")

    @staticmethod
    def _parse_amount(value, label):
        if not value:
            return None
        try:
            amount = Decimal(value.strip().replace(",", "."))
        except (InvalidOperation, ValueError):
            raise forms.ValidationError(f"Укажите корректное значение поля «{label}».")
        if not amount.is_finite() or amount < 0:
            raise forms.ValidationError(f"Поле «{label}» должно быть неотрицательным числом.")
        return amount

    def clean_amount_min(self):
        return self._parse_amount(self.cleaned_data["amount_min"], "Сумма от")

    def clean_amount_max(self):
        return self._parse_amount(self.cleaned_data["amount_max"], "Сумма до")

    def clean_counterparty_inn(self):
        value = self.cleaned_data["counterparty_inn"].strip()
        if value and (not value.isascii() or not value.isdigit() or len(value) not in (10, 12)):
            raise forms.ValidationError("ИНН должен содержать 10 цифр для организации или 12 цифр для ИП.")
        return value

    def clean_counterparty_kpp(self):
        value = self.cleaned_data["counterparty_kpp"].strip()
        if value and (not value.isascii() or not value.isdigit() or len(value) != 9):
            raise forms.ValidationError("КПП должен содержать 9 цифр.")
        return value

    def clean(self):
        cleaned_data = super().clean()
        amount_min = cleaned_data.get("amount_min")
        amount_max = cleaned_data.get("amount_max")
        inn = cleaned_data.get("counterparty_inn")
        kpp = cleaned_data.get("counterparty_kpp")

        if amount_min is not None and amount_max is not None and amount_min > amount_max:
            self.add_error("amount_max", "Максимальная сумма не может быть меньше минимальной.")
        if kpp and not inn:
            self.add_error("counterparty_kpp", "Для КПП необходимо указать ИНН организации.")
        elif kpp and len(inn) != 10:
            self.add_error("counterparty_kpp", "КПП можно указать только вместе с 10-значным ИНН организации.")
        return cleaned_data

    def save(self, commit=True):
        rule = super().save(commit=False)
        criteria = {}
        for field in ("amount_min", "amount_max"):
            value = self.cleaned_data.get(field)
            if value is not None:
                criteria[field] = str(value)
        for field in ("counterparty_inn", "counterparty_kpp"):
            value = self.cleaned_data.get(field)
            if value:
                criteria[field] = value
        rule.criteria = criteria
        if commit:
            rule.save()
            self.save_m2m()
        return rule
