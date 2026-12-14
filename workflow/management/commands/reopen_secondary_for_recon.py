"""Send ointment batches that reached Final QA without Page 28 back to Secondary Packaging.

Page 28 (Finished Product Reconciliation) must be filled, QA-verified and
Production Manager-approved before Final QA. Batches that skipped it are put
back at the end of Secondary Packaging (all IPC sections and both line
clearances stay as they were) so Page 28 can be completed.

Dry run by default:
    python manage.py reopen_secondary_for_recon 9002026
    python manage.py reopen_secondary_for_recon 9002026 --apply
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from workflow.models import BatchPhaseExecution

SENT_TO_REGULATORY_STAGES = ('regulatory_pending', 'regulatory_approved', 'completed')


class Command(BaseCommand):
    help = 'Reopen Secondary Packaging (Page 28) for ointment batches that are already at Final QA.'

    def add_arguments(self, parser):
        parser.add_argument('batch_numbers', nargs='+', help='Batch numbers, e.g. 9002026')
        parser.add_argument('--apply', action='store_true', help='Make the change (default is a dry run).')
        parser.add_argument(
            '--force', action='store_true',
            help='Also reopen batches whose release sheet was already sent to Regulatory '
                 '(the Final QA release sheet is cleared).',
        )

    def handle(self, *args, **options):
        apply_changes = options['apply']
        force = options['force']
        reopened = 0

        for batch_number in options['batch_numbers']:
            finals = BatchPhaseExecution.objects.filter(
                bmr__batch_number=batch_number,
                phase__phase_name='final_qa',
                status__in=['pending', 'in_progress'],
            ).select_related('bmr', 'bmr__product')
            if not finals:
                self.stdout.write(self.style.WARNING(f'{batch_number}: no batch waiting at Final QA - skipped.'))
                continue

            for final in finals:
                bmr = final.bmr
                label = f'{batch_number} (BMR id {bmr.pk})'
                problem = self._check(final, force)
                if problem:
                    self.stdout.write(self.style.WARNING(f'{label}: {problem} - skipped.'))
                    continue

                secondary = BatchPhaseExecution.objects.get(bmr=bmr, phase__phase_name='secondary_packaging')
                self.stdout.write(f'{label}: Final QA ({final.status}) -> back to Secondary Packaging (Page 28).')
                if not apply_changes:
                    continue

                with transaction.atomic():
                    self._reopen(final, secondary)
                reopened += 1

        if not apply_changes:
            self.stdout.write(self.style.NOTICE('Dry run only. Re-run with --apply to make the change.'))
        else:
            self.stdout.write(self.style.SUCCESS(f'Reopened {reopened} batch(es).'))

    def _check(self, final, force):
        if getattr(final.bmr.product, 'product_type', None) != 'ointment':
            return 'not an ointment (only ointments do Page 28 in Secondary Packaging)'
        secondary = BatchPhaseExecution.objects.filter(
            bmr=final.bmr, phase__phase_name='secondary_packaging'
        ).first()
        if secondary is None:
            return 'no Secondary Packaging phase'
        if secondary.status != 'completed':
            return f'Secondary Packaging is {secondary.status}, not completed'
        if (secondary.phase_data or {}).get('secondary_sections', {}).get('section_statuses', {}).get(
                'sec_fp_recon') == 'completed':
            return 'Page 28 is already complete'
        stage = (final.phase_data or {}).get('final_qa_review', {}).get('fqa_stage', 'not_started')
        if stage in SENT_TO_REGULATORY_STAGES and not force:
            return f'release sheet already at stage "{stage}" (use --force to clear it)'
        return None

    def _reopen(self, final, secondary):
        now = timezone.now().strftime('%Y-%m-%d %H:%M')
        fd = final.phase_data or {}
        if fd.get('final_qa_review'):
            fd.pop('final_qa_review')
        final.phase_data = fd
        final.status = 'not_ready'
        final.started_by = None
        final.started_date = None
        final.completed_by = None
        final.completed_date = None
        final.template_section_completed = False
        final.operator_comments = (
            (final.operator_comments or '') +
            f'\n[{now}] Returned to Secondary Packaging: Page 28 reconciliation not completed before Final QA.'
        )
        final.save()

        secondary.status = 'in_progress'
        secondary.completed_by = None
        secondary.completed_date = None
        secondary.template_section_completed = False
        secondary.operator_comments = (
            (secondary.operator_comments or '') +
            f'\n[{now}] Reopened for Page 28 (Finished Product Reconciliation).'
        )
        secondary.save()
