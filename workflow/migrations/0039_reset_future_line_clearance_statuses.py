from django.db import migrations


def reset_future_line_clearance_statuses(apps, schema_editor):
    """Hide stale LC approvals belonging to phases not yet reached.

    Some legacy batches have operator_filled LC statuses on a future phase.
    Keep the captured phase data for audit purposes, but return only the LC
    status to not_started so QA cannot approve that future phase prematurely.
    """
    BatchPhaseExecution = apps.get_model('workflow', 'BatchPhaseExecution')

    for bmr_id in BatchPhaseExecution.objects.values_list('bmr_id', flat=True).distinct():
        executions = list(
            BatchPhaseExecution.objects.filter(bmr_id=bmr_id)
            .select_related('phase')
            .order_by('phase__phase_order', 'id')
        )
        current = next(
            (execution for execution in executions
             if execution.status in ('pending', 'in_progress')),
            None,
        )
        if current is None:
            continue

        for execution in executions:
            if execution.phase.phase_order <= current.phase.phase_order:
                continue

            updates = {}
            if execution.beginning_lc_status == 'operator_filled':
                updates['beginning_lc_status'] = 'not_started'
            if execution.ending_lc_status == 'operator_filled':
                updates['ending_lc_status'] = 'not_started'
            if updates:
                BatchPhaseExecution.objects.filter(pk=execution.pk).update(**updates)


def restore_future_line_clearance_statuses(apps, schema_editor):
    # The captured phase data remains available for audit, so rollback cannot
    # reliably reconstruct the prior status. Deliberately leave the corrected
    # safe state in place rather than restoring unsafe approvals.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('workflow', '0038_clear_variant_ambiguous_capsule_packing'),
    ]

    operations = [
        migrations.RunPython(
            reset_future_line_clearance_statuses,
            restore_future_line_clearance_statuses,
        ),
    ]
