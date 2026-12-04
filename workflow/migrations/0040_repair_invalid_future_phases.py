from django.db import migrations


def repair_invalid_future_phases(apps, schema_editor):
    """Reset future phase rows that were activated before their prerequisites."""
    BatchPhaseExecution = apps.get_model('workflow', 'BatchPhaseExecution')

    for bmr_id in BatchPhaseExecution.objects.values_list('bmr_id', flat=True).distinct():
        executions = list(
            BatchPhaseExecution.objects.filter(bmr_id=bmr_id)
            .select_related('phase')
            .order_by('phase__phase_order', 'id')
        )
        gate_found = False

        for execution in executions:
            if not gate_found and execution.status in ('completed', 'skipped'):
                continue
            if not gate_found:
                gate_found = True
                continue

            updates = {}
            if execution.status == 'in_progress':
                updates.update({
                    'status': 'not_ready',
                    'started_by_id': None,
                    'started_date': None,
                })
            # Preserve any legitimate QA approval. Only an unapproved future
            # LC can be repaired by this migration.
            if execution.beginning_lc_status == 'operator_filled':
                updates['beginning_lc_status'] = 'not_started'
            if execution.ending_lc_status == 'operator_filled':
                updates['ending_lc_status'] = 'not_started'

            if updates:
                BatchPhaseExecution.objects.filter(pk=execution.pk).update(**updates)


def keep_repaired_state(apps, schema_editor):
    # The migration intentionally preserves the safe workflow state on reverse.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('workflow', '0039_reset_future_line_clearance_statuses'),
    ]

    operations = [
        migrations.RunPython(repair_invalid_future_phases, keep_repaired_state),
    ]
