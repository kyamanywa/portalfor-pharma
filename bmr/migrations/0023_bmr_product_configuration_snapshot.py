from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bmr', '0022_add_qc_rejected_signature_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='bmr',
            name='product_configuration_snapshot',
            field=models.JSONField(blank=True, default=dict, help_text='Product routing configuration captured when this BMR was created.'),
        ),
    ]