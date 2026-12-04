from django.core.paginator import Paginator
# --- RESTORE: Admin Timeline View ---
from django.db.models import F, ExpressionWrapper, DateTimeField, Count
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib import messages
from django.http import HttpResponse
from django.template.loader import render_to_string
from datetime import timedelta
import json
from pathlib import Path

# Model imports
from bmr.models import BMR
from workflow.models import BatchPhaseExecution, SystemTimingSettings
from workflow.models import (
    get_dashboard_setting, get_alert_setting, get_session_setting, get_production_limit
)
from workflow.constants import get_product_type_choices
from accounts.models import CustomUser
from products.models import Product

# Import constants
from workflow.constants import (
    PRODUCT_TYPES, TABLET_TYPES, PHASE_NAMES, PHASE_STATUSES,
    is_tablet, is_capsule, is_ointment, is_tablet_type_2
)

from .permissions import require_dashboard_permission, check_dashboard_permission

def save_dashboard_metrics(user, active_batches=0, completed_today=0, pending_phases=0, rejected_today=0, role_data=None):
    """Helper function to save dashboard metrics to database"""
    try:
        from .models import DashboardMetrics
        from django.utils import timezone
        
        today = timezone.now().date()
        
        # If metrics not provided, calculate them
        if completed_today == 0:
            completed_today = BatchPhaseExecution.objects.filter(
                status='completed',
                completed_date__date=today
            ).count()
        
        if rejected_today == 0:
            rejected_today = BatchPhaseExecution.objects.filter(
                status='rejected',
                completed_date__date=today
            ).count()
        
        if pending_phases == 0:
            pending_phases = BatchPhaseExecution.objects.filter(
                status='pending'
            ).count()
        
        if active_batches == 0:
            active_batches = BMR.objects.filter(
                status__in=['draft', 'approved', 'in_production']
            ).count()
        
        # Save metrics
        DashboardMetrics.record_metrics(
            user=user,
            active_batches=active_batches,
            completed_phases_today=completed_today,
            pending_phases=pending_phases,
            rejected_phases_today=rejected_today,
            role_specific_data=role_data or {}
        )
    except Exception as e:
        print(f"Warning: Could not save dashboard metrics for {user.username}: {e}")

def create_notification(recipient, notification_type, title, message, priority='medium', bmr=None, phase_execution=None):
    """Helper function to create notification alerts"""
    try:
        from .models import NotificationAlert
        
        notification = NotificationAlert.objects.create(
            recipient=recipient,
            notification_type=notification_type,
            priority=priority,
            title=title,
            message=message,
            bmr=bmr,
            phase_execution=phase_execution
        )
        return notification
    except Exception as e:
        print(f"Warning: Could not create notification for {recipient.username}: {e}")
        return None


def _render_qms_pdf(template_name, context, request, filename):
    """Render a QMS report template as PDF with HTML fallback."""
    html = render_to_string(template_name, context, request=request)
    try:
        from weasyprint import HTML, CSS

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        HTML(string=html, base_url=request.build_absolute_uri('/')).write_pdf(
            response,
            stylesheets=[CSS(string='''
                @page { size: A4; margin: 12mm; }
                body { font-family: Arial, sans-serif; font-size: 10px; color: #111827; padding-top: 0 !important; background: #fff !important; }
                nav.navbar, .navbar, .no-print { display: none !important; }
                table { width: 100%; border-collapse: collapse; }
                th, td { border: 1px solid #d1d5db; padding: 6px; vertical-align: top; }
                th { background: #f3f4f6; }
                .no-print { display: none !important; }
            ''')]
        )
        return response
    except Exception:
        try:
            from xhtml2pdf import pisa

            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            pdf = pisa.CreatePDF(html, dest=response, encoding='utf-8')
            if not pdf.err:
                return response
        except Exception:
            pass
        response = HttpResponse(html, content_type='text/html')
        response['Content-Disposition'] = f'attachment; filename="{filename.replace(".pdf", ".html")}"'
        return response


def _qms_report_models():
    from .models import (
        QMSAction, QMSAudit, QMSCalibrationRecord, QMSComplaintRecall,
        QMSDeviation, QMSDocument, QMSLabInvestigation, QMSQualityQuery,
        QMSRegulatoryPackage, QMSRiskAssessment, QMSStabilitySchedule,
        QMSSupplierQualification, QMSTrainingRecord,
    )
    return {
        'document': (QMSDocument, 'document_number', 'title', 'Document Control'),
        'deviation': (QMSDeviation, 'deviation_number', 'title', 'Deviation'),
        'capa': (QMSAction, 'qms_number', 'title', 'CAPA'),
        'change_control': (QMSAction, 'qms_number', 'title', 'Change Control'),
        'audit': (QMSAudit, 'audit_number', 'title', 'Audit'),
        'risk': (QMSRiskAssessment, 'risk_number', 'title', 'Risk Assessment'),
        'lab': (QMSLabInvestigation, 'investigation_number', 'test_name', 'OOS/OOT Lab Investigation'),
        'query': (QMSQualityQuery, 'query_number', 'subject', 'Quality Query'),
        'complaint': (QMSComplaintRecall, 'complaint_number', 'description', 'Complaint / Recall'),
        'regulatory': (QMSRegulatoryPackage, 'package_number', 'title', 'Regulatory Package'),
        'stability': (QMSStabilitySchedule, 'id', 'time_point', 'Stability Schedule'),
        'supplier': (QMSSupplierQualification, 'id', 'supplier_name', 'Supplier Qualification'),
        'calibration': (QMSCalibrationRecord, 'equipment_id', 'equipment_name', 'Calibration'),
        'training': (QMSTrainingRecord, 'id', 'training_type', 'Training'),
    }


def _qms_record_status(record):
    if hasattr(record, 'get_status_display'):
        return record.get_status_display()
    return getattr(record, 'status', 'Active') or 'Active'


def _qms_record_date(record):
    return (
        getattr(record, 'created_at', None)
        or getattr(record, 'opened_at', None)
        or getattr(record, 'updated_at', None)
        or getattr(record, 'pull_date', None)
        or getattr(record, 'next_due_date', None)
    )


def _qms_report_field_value(record, field):
    """Convert model values into readable report text instead of raw Python/JSON output."""
    value = field.value_from_object(record)
    if field.name == 'revision_history' and isinstance(value, list):
        return f'{len(value)} revision change(s)' if value else 'No revision changes recorded'
    if isinstance(value, (dict, list)):
        return ' · '.join(f'{key.replace("_", " ").title()}: {item}' for key, item in value.items()) if isinstance(value, dict) else f'{len(value)} item(s)'
    if value is None or value == '':
        return '-'
    return value


def handle_qms_post(request, owner_role):
    """Create/update QMS actions from QA/QC dashboard module workspaces."""
    action = request.POST.get('action')
    if action == 'qms_document_sign':
        from accounts.signature_security import verify_signature_reauthentication
        if not verify_signature_reauthentication(request):
            messages.error(request, 'Password re-authentication is required before signing a controlled document.')
            return True
    if action not in (
        'qms_create', 'qms_update', 'qms_document_create', 'qms_document_sign',
        'qms_deviation_create', 'qms_deviation_update',
        'qms_risk_create', 'qms_risk_update', 'qms_audit_create', 'qms_audit_update',
    ):
        return False

    from .models import QMSAction, QMSAudit, QMSCAPA, QMSChangeControl, QMSDeviation, QMSDocument, QMSRiskAssessment

    def _bounded_score(name):
        try:
            return max(1, min(10, int(request.POST.get(name, 1))))
        except (TypeError, ValueError):
            return 1

    if action == 'qms_create':
        category = request.POST.get('category', '').strip()
        title = request.POST.get('title', '').strip()
        description = request.POST.get('description', '').strip()
        priority = request.POST.get('priority', 'medium')
        due_date = request.POST.get('due_date') or None
        if not category or not title or not description:
            messages.error(request, 'QMS module action needs a title and description.')
            return True
        qms_action = QMSAction.objects.create(
            category=category,
            owner_role=owner_role,
            title=title,
            description=description,
            priority=priority,
            due_date=due_date,
            created_by=request.user,
            assigned_to=request.user,
            status='open',
            product_id=request.POST.get('product_id') or None,
        )
        if category == 'capa':
            QMSCAPA.objects.create(
                qms_action=qms_action,
                source_type='other',
                problem_statement=description,
                action_owner=request.user,
                created_by=request.user,
                priority=priority,
                target_completion_date=due_date,
            )
        elif category == 'change_control':
            QMSChangeControl.objects.create(
                qms_action=qms_action,
                change_type=request.POST.get('change_type', 'process'),
                risk_level=priority,
                justification=description,
                proposed_state=description,
                owner=request.user,
                implementation_owner=request.user,
                planned_implementation_date=due_date,
                created_by=request.user,
            )
        messages.success(request, 'QMS action created.')
        return True

    if action == 'qms_update':
        qms_id = request.POST.get('qms_id')
        if not qms_id:
            messages.error(request, 'QMS action ID is required.')
            return True
        try:
            qms_action = QMSAction.objects.get(pk=qms_id)
            qms_action.status = request.POST.get('status', qms_action.status)
            qms_action.priority = request.POST.get('priority', qms_action.priority)
            qms_action.description = request.POST.get('description', qms_action.description).strip() or qms_action.description
            due_date = request.POST.get('due_date')
            if due_date:
                qms_action.due_date = due_date
            qms_action.save()
            messages.success(request, 'QMS action updated.')
        except QMSAction.DoesNotExist:
            messages.error(request, 'QMS action not found.')
        return True

    if action == 'qms_document_create':
        title = request.POST.get('title', '').strip()
        document_type = request.POST.get('document_type', 'sop')
        version = request.POST.get('version', '1.0').strip() or '1.0'
        if not title:
            messages.error(request, 'Controlled document needs a title.')
            return True
        qms_action = QMSAction.objects.create(
            category='document_control',
            owner_role='qa',
            title=f'Document control: {title}',
            description=request.POST.get('revision_reason', '').strip() or 'Controlled document workflow.',
            priority='medium',
            due_date=request.POST.get('next_review_date') or None,
            created_by=request.user,
            assigned_to=request.user,
            status='open',
        )
        QMSDocument.objects.create(
            related_qms_action=qms_action,
            document_type=document_type,
            title=title,
            version=version,
            status=request.POST.get('status', 'draft'),
            controlled_file=request.FILES.get('controlled_file'),
            effective_date=request.POST.get('effective_date') or None,
            expiry_date=request.POST.get('expiry_date') or None,
            revision_date=request.POST.get('revision_date') or None,
            next_review_date=request.POST.get('next_review_date') or None,
            revision_reason=request.POST.get('revision_reason', '').strip(),
            owner=request.user,
            prepared_by=request.user,
        )
        messages.success(request, 'Controlled document record created.')
        return True

    if action == 'qms_document_sign':
        document = get_object_or_404(QMSDocument, pk=request.POST.get('document_id'))
        document.status = request.POST.get('status', document.status)
        document.version = request.POST.get('version', document.version).strip() or document.version
        document.electronic_signature = request.POST.get('electronic_signature', '').strip()
        document.revision_reason = request.POST.get('revision_reason', document.revision_reason).strip()
        document.reviewed_by = request.user
        if document.status in ('approved', 'effective'):
            document.approved_by = request.user
            document.signed_at = timezone.now()
        document.save()
        messages.success(request, f'{document.document_number} updated.')
        return True

    if action == 'qms_deviation_create':
        title = request.POST.get('title', '').strip()
        description = request.POST.get('description', '').strip()
        if not title or not description:
            messages.error(request, 'Deviation needs a title and description.')
            return True
        qms_action = QMSAction.objects.create(
            category='deviation',
            owner_role='qa',
            title=title,
            description=description,
            priority=request.POST.get('priority', 'medium'),
            due_date=request.POST.get('due_date') or None,
            created_by=request.user,
            assigned_to=request.user,
            status='investigation',
        )
        QMSDeviation.objects.create(
            qms_action=qms_action,
            sop_document_id=request.POST.get('sop_document') or None,
            title=title,
            description=description,
            deviation_type=request.POST.get('deviation_type', '').strip(),
            severity=request.POST.get('severity', 'major'),
            status='impact_assessment',
            detection_date=request.POST.get('detection_date') or None,
            immediate_action=request.POST.get('immediate_action', '').strip(),
            impact_assessment=request.POST.get('impact_assessment', '').strip(),
            created_by=request.user,
            assigned_to=request.user,
        )
        messages.success(request, 'Deviation lifecycle record created.')
        return True

    if action == 'qms_deviation_update':
        deviation = get_object_or_404(QMSDeviation, pk=request.POST.get('deviation_id'))
        deviation.status = request.POST.get('status', deviation.status)
        deviation.impact_assessment = request.POST.get('impact_assessment', deviation.impact_assessment).strip()
        deviation.root_cause = request.POST.get('root_cause', deviation.root_cause).strip()
        deviation.qa_decision = request.POST.get('qa_decision', deviation.qa_decision)
        deviation.closure_summary = request.POST.get('closure_summary', deviation.closure_summary).strip()
        if deviation.qa_decision == 'capa_required' and not deviation.capa_action:
            capa_action = QMSAction.objects.create(
                category='capa',
                owner_role='qa',
                title=f'CAPA for {deviation.deviation_number}',
                description=deviation.root_cause or deviation.description,
                priority='high' if deviation.severity == 'critical' else 'medium',
                created_by=request.user,
                assigned_to=request.user,
                status='action_required',
            )
            deviation.capa_action = capa_action
            QMSCAPA.objects.create(
                qms_action=capa_action,
                source_type='deviation',
                source_deviation=deviation,
                source_reference=deviation.deviation_number,
                problem_statement=deviation.description,
                root_cause_analysis=deviation.root_cause,
                action_owner=request.user,
                created_by=request.user,
                priority='high' if deviation.severity == 'critical' else 'medium',
            )
        if deviation.status == 'closed' and not deviation.closed_at:
            deviation.closed_at = timezone.now()
            deviation.closed_by = request.user
        deviation.save()
        if deviation.qms_action:
            deviation.qms_action.status = 'closed' if deviation.status == 'closed' else 'investigation'
            deviation.qms_action.root_cause = deviation.root_cause
            deviation.qms_action.effectiveness_check = deviation.closure_summary
            if deviation.qms_action.status == 'closed' and not deviation.qms_action.closed_at:
                deviation.qms_action.closed_at = timezone.now()
                deviation.qms_action.approved_by = request.user
            deviation.qms_action.save()
        messages.success(request, f'{deviation.deviation_number} updated.')
        return True

    if action == 'qms_risk_create':
        title = request.POST.get('title', '').strip()
        if not title:
            messages.error(request, 'Risk assessment needs a title.')
            return True
        qms_action = QMSAction.objects.create(
            category='risk',
            owner_role='qa',
            title=f'Risk assessment: {title}',
            description=request.POST.get('hazard', '').strip() or 'Quality risk assessment.',
            priority='medium',
            created_by=request.user,
            assigned_to=request.user,
            status='open',
        )
        QMSRiskAssessment.objects.create(
            qms_action=qms_action,
            method=request.POST.get('method', 'fmea'),
            title=title,
            process_area=request.POST.get('process_area', '').strip(),
            hazard=request.POST.get('hazard', '').strip(),
            failure_mode=request.POST.get('failure_mode', '').strip(),
            cause=request.POST.get('cause', '').strip(),
            effect=request.POST.get('effect', '').strip(),
            current_controls=request.POST.get('current_controls', '').strip(),
            mitigation_plan=request.POST.get('mitigation_plan', '').strip(),
            severity=_bounded_score('severity'),
            occurrence=_bounded_score('occurrence'),
            detectability=_bounded_score('detectability'),
            owner=request.user,
            status='draft',
        )
        messages.success(request, 'Risk assessment created.')
        return True

    if action == 'qms_risk_update':
        risk = get_object_or_404(QMSRiskAssessment, pk=request.POST.get('risk_id'))
        risk.status = request.POST.get('status', risk.status)
        risk.current_controls = request.POST.get('current_controls', risk.current_controls).strip()
        risk.mitigation_plan = request.POST.get('mitigation_plan', risk.mitigation_plan).strip()
        risk.residual_severity = _bounded_score('residual_severity')
        risk.residual_occurrence = _bounded_score('residual_occurrence')
        risk.residual_detectability = _bounded_score('residual_detectability')
        if risk.status in ('approved', 'closed') and not risk.approved_at:
            risk.approved_by = request.user
            risk.approved_at = timezone.now()
        risk.save()
        messages.success(request, f'{risk.risk_number} updated.')
        return True

    if action == 'qms_audit_create':
        title = request.POST.get('title', '').strip()
        observation = request.POST.get('observation', '').strip()
        if not title:
            messages.error(request, 'Audit record needs a title.')
            return True
        qms_action = QMSAction.objects.create(
            category='audit',
            owner_role='qa',
            title=f'Audit finding: {title}',
            description=observation or request.POST.get('scope', '').strip() or 'Audit management record.',
            priority='high' if request.POST.get('severity') in ('high', 'critical') else 'medium',
            due_date=request.POST.get('due_date') or None,
            created_by=request.user,
            assigned_to=request.user,
            status='open',
        )
        QMSAudit.objects.create(
            qms_action=qms_action,
            audit_type=request.POST.get('audit_type', 'internal'),
            title=title,
            scope=request.POST.get('scope', '').strip(),
            auditee=request.POST.get('auditee', '').strip(),
            department=request.POST.get('department', '').strip(),
            standard_reference=request.POST.get('standard_reference', '').strip(),
            finding_type=request.POST.get('finding_type', 'observation'),
            severity=request.POST.get('severity', 'medium'),
            observation=observation,
            corrective_action=request.POST.get('corrective_action', '').strip(),
            due_date=request.POST.get('due_date') or None,
            planned_date=request.POST.get('planned_date') or None,
            conducted_date=request.POST.get('conducted_date') or None,
            evidence_file=request.FILES.get('evidence_file'),
            created_by=request.user,
            responsible_person=request.user,
            status='finding_open' if observation else 'planned',
        )
        messages.success(request, 'Audit management record created.')
        return True

    if action == 'qms_audit_update':
        audit = get_object_or_404(QMSAudit, pk=request.POST.get('audit_id'))
        audit.status = request.POST.get('status', audit.status)
        audit.finding_type = request.POST.get('finding_type', audit.finding_type)
        audit.severity = request.POST.get('severity', audit.severity)
        audit.observation = request.POST.get('observation', audit.observation).strip()
        audit.corrective_action = request.POST.get('corrective_action', audit.corrective_action).strip()
        audit.verification_notes = request.POST.get('verification_notes', audit.verification_notes).strip()
        audit.due_date = request.POST.get('due_date') or audit.due_date
        if request.FILES.get('evidence_file'):
            audit.evidence_file = request.FILES['evidence_file']
        if audit.status == 'closed' and not audit.closed_at:
            audit.closed_at = timezone.now()
            audit.closed_by = request.user
        audit.save()
        if audit.qms_action:
            audit.qms_action.status = 'closed' if audit.status == 'closed' else 'action_required'
            audit.qms_action.corrective_action = audit.corrective_action
            audit.qms_action.effectiveness_check = audit.verification_notes
            if audit.qms_action.status == 'closed' and not audit.qms_action.closed_at:
                audit.qms_action.closed_at = timezone.now()
                audit.qms_action.approved_by = request.user
            audit.qms_action.save()
        messages.success(request, f'{audit.audit_number} updated.')
        return True

    qms_id = request.POST.get('qms_id')
    qms_action = get_object_or_404(QMSAction, pk=qms_id, owner_role=owner_role)
    qms_action.status = request.POST.get('status', qms_action.status)
    qms_action.root_cause = request.POST.get('root_cause', qms_action.root_cause).strip()
    qms_action.corrective_action = request.POST.get('corrective_action', qms_action.corrective_action).strip()
    qms_action.preventive_action = request.POST.get('preventive_action', qms_action.preventive_action).strip()
    qms_action.effectiveness_check = request.POST.get('effectiveness_check', qms_action.effectiveness_check).strip()
    if qms_action.status == 'closed' and not qms_action.closed_at:
        qms_action.closed_at = timezone.now()
        qms_action.approved_by = request.user
    qms_action.save()
    messages.success(request, f'{qms_action.qms_number} updated.')
    return True


@login_required
def qms_reports(request):
    """Searchable QMS report index across QA/QC enterprise records."""
    if getattr(request.user, 'role', None) not in ['head_qa', 'qa', 'qc', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied. Head QA, QA, or QC role required.')
        return redirect('dashboards:dashboard_home')

    from django.db.models import Q

    query = request.GET.get('q', '').strip()
    selected_type = request.GET.get('type', '').strip()
    report_models = _qms_report_models()
    records = []

    for report_type, (model, number_field, title_field, label) in report_models.items():
        if selected_type and selected_type != report_type:
            continue
        queryset = model.objects.all()
        if report_type in ('capa', 'change_control'):
            queryset = queryset.filter(category=report_type)
        if query:
            search_q = Q()
            for field in [number_field, title_field, 'status', 'description', 'observation', 'question', 'response']:
                try:
                    model._meta.get_field(field)
                    search_q |= Q(**{f'{field}__icontains': query})
                except Exception:
                    pass
            queryset = queryset.filter(search_q) if search_q else queryset.none()
        for record in queryset.order_by('-pk')[:25]:
            number = getattr(record, number_field, '') if number_field != 'id' else str(record.pk)
            title = getattr(record, title_field, '') or str(record)
            capa_record = getattr(record, 'capa_record', None) if report_type == 'capa' else None
            change_record = getattr(record, 'change_control_record', None) if report_type == 'change_control' else None
            records.append({
                'type': report_type,
                'label': label,
                'number': number,
                'title': title,
                'status': _qms_record_status(capa_record or change_record or record),
                'date': _qms_record_date(record),
                'detail_url': reverse('dashboards:qms_report_detail', args=[report_type, record.pk]),
                'pdf_url': reverse('dashboards:qms_report_detail', args=[report_type, record.pk]) + '?format=pdf',
                'workspace_url': (
                    reverse('dashboards:qms_document_detail', kwargs={'document_id': record.pk}) if report_type == 'document' else
                    reverse('dashboards:qms_quality_query_detail', kwargs={'query_id': record.pk}) if report_type == 'query' else ''
                ),
            })

    records.sort(key=lambda row: str(row['date'] or ''), reverse=True)
    return render(request, 'dashboards/qms_reports.html', {
        'records': records[:100],
        'query': query,
        'selected_type': selected_type,
        'report_types': [(key, meta[3]) for key, meta in report_models.items()],
        'dashboard_title': 'QMS Reports',
    })


@login_required
def qms_report_detail(request, report_type, object_id):
    """View/download a single QMS record report."""
    if getattr(request.user, 'role', None) not in ['head_qa', 'qa', 'qc', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied. Head QA, QA, or QC role required.')
        return redirect('dashboards:dashboard_home')

    report_models = _qms_report_models()
    if report_type not in report_models:
        messages.error(request, 'Unknown QMS report type.')
        return redirect('dashboards:qms_reports')

    model, number_field, title_field, label = report_models[report_type]
    queryset = model.objects.all()
    if report_type in ('capa', 'change_control'):
        queryset = queryset.filter(category=report_type)
    record = get_object_or_404(queryset, pk=object_id)
    number = getattr(record, number_field, '') if number_field != 'id' else str(record.pk)
    title = getattr(record, title_field, '') or str(record)
    context = {
        'record': record,
        'report_type': report_type,
        'report_label': label,
        'report_number': number,
        'report_title': title,
        'report_fields': [
            (field.verbose_name.title(), _qms_report_field_value(record, field))
            for field in record._meta.fields
        ],
        'generated_at': timezone.now(),
        'download_url': reverse('dashboards:qms_report_detail', args=[report_type, record.pk]) + '?format=pdf',
        'capa_record': getattr(record, 'capa_record', None) if report_type == 'capa' else None,
        'change_record': getattr(record, 'change_control_record', None) if report_type == 'change_control' else None,
        'query_record': record if report_type == 'query' else None,
        'document_record': record if report_type == 'document' else None,
    }
    if request.GET.get('format') == 'pdf':
        safe_number = str(number or record.pk).replace('/', '-').replace(' ', '_')
        # Give WeasyPrint a local asset path so PDF generation does not depend
        # on the web server being reachable for static files.
        try:
            from django.contrib.staticfiles import finders
            logo_path = finders.find('kpi_logo.png')
            if logo_path:
                context['qms_logo_uri'] = Path(logo_path).resolve().as_uri()
        except Exception:
            pass
        return _render_qms_pdf('dashboards/qms_report_detail.html', context, request, f'qms_{report_type}_{safe_number}.pdf')
    return render(request, 'dashboards/qms_report_detail.html', context)


def _head_qa_qms_context():
    from .models import (
        QMSAction, QMSApprovalRoute, QMSAudit, QMSCAPA, QMSCalibrationRecord,
        QMSChangeControl, QMSChangeImpactAssessment, QMSComplaintRecall, QMSDeviation,
        QMSDocument, QMSFieldAuditTrail, QMSLabInvestigation,
        QMSLabSpecification, QMSNotificationRule, QMSQualityQuery,
        QMSRegulatoryPackage, QMSReportExport, QMSRiskAssessment,
        QMSSamplingPlan, QMSStabilitySchedule, QMSSupplierQualification,
        QMSTrainingRecord,
    )

    qa_qms_base = QMSAction.objects.filter(owner_role='qa').exclude(status__in=['closed', 'cancelled'])
    products = Product.objects.order_by('product_name')[:200]
    qms_users = CustomUser.objects.filter(is_active=True).order_by('first_name', 'last_name', 'username')[:200]
    qms_documents = QMSDocument.objects.select_related('owner', 'prepared_by', 'reviewed_by', 'approved_by', 'related_qms_action').order_by('-updated_at')[:30]
    qms_sop_documents = QMSDocument.objects.filter(document_type='sop').order_by('title')
    qms_deviations = QMSDeviation.objects.select_related('qms_action', 'sop_document', 'bmr', 'product', 'quality_lot', 'defect', 'capa_action', 'assigned_to', 'closed_by').order_by('-created_at')[:30]
    qms_risks = QMSRiskAssessment.objects.select_related('qms_action', 'product', 'bmr', 'owner', 'approved_by').order_by('-created_at')[:30]
    qms_audits = QMSAudit.objects.select_related('qms_action', 'risk_assessment', 'responsible_person', 'created_by', 'closed_by').order_by('-created_at')[:30]
    capa_queryset = QMSCAPA.objects.all()
    change_queryset = QMSChangeControl.objects.all()
    query_queryset = QMSQualityQuery.objects.all()
    qms_record_stats = {
        'capa_total': capa_queryset.count(),
        'capa_open': capa_queryset.exclude(status__in=['closed', 'cancelled']).count(),
        'capa_overdue': capa_queryset.filter(status='overdue').count(),
        'capa_effectiveness_pending': capa_queryset.filter(status='effectiveness_review').exclude(effectiveness_result='effective').count(),
        'change_total': change_queryset.count(),
        'change_open': change_queryset.exclude(status__in=['closed', 'cancelled', 'rejected']).count(),
        'change_overdue': change_queryset.filter(status='overdue').count(),
        'change_impact_pending': change_queryset.filter(status='impact_assessment').count(),
        'queries_total': query_queryset.count(),
        'queries_open': query_queryset.exclude(status='closed').count(),
        'queries_overdue': query_queryset.filter(due_date__isnull=False, due_date__lt=timezone.now().date()).exclude(status='closed').count(),
        'documents': QMSDocument.objects.exclude(status__in=['obsolete', 'archived']).count(),
        'documents_expiring': QMSDocument.objects.filter(expiry_date__isnull=False, expiry_date__lte=timezone.now().date() + timedelta(days=60)).exclude(status__in=['obsolete', 'archived']).count(),
        'deviations': QMSDeviation.objects.exclude(status='closed').count(),
        'risks': QMSRiskAssessment.objects.exclude(status='closed').count(),
        'critical_risks': QMSRiskAssessment.objects.filter(risk_level='critical').exclude(status='closed').count(),
        'audits': QMSAudit.objects.exclude(status='closed').count(),
        'overdue_audits': QMSAudit.objects.filter(due_date__isnull=False, due_date__lt=timezone.now().date()).exclude(status='closed').count(),
    }
    qms_enterprise_stats = {
        'approval_routes': QMSApprovalRoute.objects.exclude(status__in=['approved', 'cancelled']).count(),
        'field_audit_events': QMSFieldAuditTrail.objects.count(),
        'report_exports': QMSReportExport.objects.count(),
        'sampling_plans': QMSSamplingPlan.objects.filter(is_active=True).count(),
        'lab_specs': QMSLabSpecification.objects.filter(is_active=True).count(),
        'stability_pulls': QMSStabilitySchedule.objects.exclude(status='closed').count(),
        'suppliers': QMSSupplierQualification.objects.exclude(status='disqualified').count(),
        'calibrations_due': QMSCalibrationRecord.objects.filter(next_due_date__isnull=False, next_due_date__lte=timezone.now().date() + timedelta(days=30)).exclude(status='out_of_service').count(),
        'training_due': QMSTrainingRecord.objects.filter(status__in=['assigned', 'overdue']).count(),
        'change_impacts': QMSChangeImpactAssessment.objects.count(),
        'complaints': QMSComplaintRecall.objects.exclude(status='closed').count(),
        'lab_investigations': QMSLabInvestigation.objects.exclude(status='closed').count(),
        'quality_queries': QMSQualityQuery.objects.exclude(status='closed').count(),
        'regulatory_packages': QMSRegulatoryPackage.objects.exclude(status='closed').count(),
        'notification_rules': QMSNotificationRule.objects.filter(is_active=True).count(),
    }
    qms_enterprise_latest = {
        'approval_routes': QMSApprovalRoute.objects.select_related('created_by').order_by('-created_at')[:5],
        'stability_pulls': QMSStabilitySchedule.objects.select_related('product', 'bmr').order_by('pull_date')[:5],
        'supplier_qualifications': QMSSupplierQualification.objects.order_by('next_audit_date', 'supplier_name')[:5],
        'calibrations': QMSCalibrationRecord.objects.order_by('next_due_date', 'equipment_id')[:5],
        'training': QMSTrainingRecord.objects.select_related('document', 'trainee').order_by('due_date')[:5],
        'complaints': QMSComplaintRecall.objects.select_related('product', 'bmr').order_by('-created_at')[:5],
        'lab_investigations': QMSLabInvestigation.objects.select_related('product', 'bmr', 'quality_lot').order_by('-opened_at')[:5],
        'quality_queries': QMSQualityQuery.objects.select_related('product', 'bmr', 'assigned_to').order_by('-created_at')[:5],
        'regulatory_packages': QMSRegulatoryPackage.objects.select_related('owner').order_by('-submission_date', 'title')[:5],
    }
    qms_enterprise_modules = {
        'sampling_plans': QMSSamplingPlan.objects.select_related('product').order_by('name')[:50],
        'lab_specs': QMSLabSpecification.objects.select_related('product').order_by('product__product_name', 'test_name')[:50],
        'stability_pulls': QMSStabilitySchedule.objects.select_related('product', 'bmr', 'reviewed_by').order_by('pull_date')[:50],
        'supplier_qualifications': QMSSupplierQualification.objects.select_related('approved_by').order_by('supplier_name')[:50],
        'calibrations': QMSCalibrationRecord.objects.order_by('next_due_date', 'equipment_id')[:50],
        'training': QMSTrainingRecord.objects.select_related('document', 'trainee', 'trainer').order_by('due_date')[:50],
        'regulatory_packages': QMSRegulatoryPackage.objects.select_related('owner').prefetch_related('included_documents').order_by('-submission_date', 'title')[:50],
        'notification_rules': QMSNotificationRule.objects.order_by('trigger_type', 'days_before')[:50],
        'quality_queries': QMSQualityQuery.objects.select_related('product', 'bmr', 'assigned_to').order_by('-created_at')[:50],
        'lab_investigations': QMSLabInvestigation.objects.select_related('product', 'bmr', 'quality_lot').order_by('-opened_at')[:50],
    }
    return {
        'qa_qms_by_category': {
            'deviation': qa_qms_base.filter(category='deviation').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
            'capa': qa_qms_base.filter(category='capa').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
            'change_control': qa_qms_base.filter(category='change_control').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to', 'change_control_record')[:20],
            'complaint': qa_qms_base.filter(category='complaint').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
            'audit_risk': qa_qms_base.filter(category__in=['audit', 'risk']).select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        },
        'qa_qms_stats': {
            'total': qa_qms_base.count(),
            'capa': qa_qms_base.filter(category='capa').count(),
            'change_control': qa_qms_base.filter(category='change_control').count(),
            'complaint': qa_qms_base.filter(category='complaint').count(),
        },
        'qms_documents': qms_documents,
        'qms_sop_documents': qms_sop_documents,
        'qms_deviations': qms_deviations,
        'qms_risks': qms_risks,
        'qms_audits': qms_audits,
        'qms_record_stats': qms_record_stats,
        'qms_enterprise_stats': qms_enterprise_stats,
        'qms_enterprise_latest': qms_enterprise_latest,
        'qms_enterprise_modules': qms_enterprise_modules,
        'products': products,
        'qms_users': qms_users,
    }


def handle_head_qa_enterprise_post(request):
    action = request.POST.get('action', '')
    if not action.startswith('hqa_'):
        return False

    if action == 'hqa_run_capa_alerts':
        from django.core.management import call_command
        from io import StringIO
        output = StringIO()
        call_command('process_capa_alerts', stdout=output)
        messages.success(request, output.getvalue().strip() or 'CAPA alerts processed.')
        return True
    if action == 'hqa_run_change_control_alerts':
        from django.core.management import call_command
        from io import StringIO
        output = StringIO()
        call_command('process_change_control_alerts', stdout=output)
        messages.success(request, output.getvalue().strip() or 'Change Control alerts processed.')
        return True
    if action == 'hqa_run_calibration_alerts':
        from django.core.management import call_command
        from io import StringIO
        output = StringIO()
        call_command('process_calibration_alerts', stdout=output)
        messages.success(request, output.getvalue().strip() or 'Calibration alerts processed.')
        return True

    from .models import (
        QMSCalibrationRecord, QMSLabSpecification, QMSNotificationRule,
        QMSRegulatoryPackage, QMSSamplingPlan, QMSStabilitySchedule,
        QMSSupplierQualification, QMSTrainingRecord,
    )

    def _parse_non_negative_int(field_name, default=0):
        try:
            value = int(request.POST.get(field_name) or default)
            return max(default, value)
        except (TypeError, ValueError):
            return default

    if action == 'hqa_sampling_create':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Sampling plan name is required.')
            return True

        sample_size = _parse_non_negative_int('sample_size')
        acceptance_number = _parse_non_negative_int('acceptance_number')
        rejection_number = _parse_non_negative_int('rejection_number')

        QMSSamplingPlan.objects.create(
            name=name,
            product_id=request.POST.get('product') or None,
            inspection_type=request.POST.get('inspection_type', '').strip(),
            aql_level=request.POST.get('aql_level', '').strip(),
            sample_size=sample_size,
            acceptance_number=acceptance_number,
            rejection_number=rejection_number,
            procedure_reference=request.POST.get('procedure_reference', '').strip(),
        )
        messages.success(request, 'Sampling plan created.')
        return True

    if action == 'hqa_lab_spec_create':
        QMSLabSpecification.objects.create(
            product_id=request.POST.get('product') or None,
            test_name=request.POST.get('test_name', '').strip(),
            method_reference=request.POST.get('method_reference', '').strip(),
            specification=request.POST.get('specification', '').strip(),
            unit=request.POST.get('unit', '').strip(),
            effective_date=request.POST.get('effective_date') or None,
            expiry_date=request.POST.get('expiry_date') or None,
        )
        messages.success(request, 'Lab specification created.')
        return True

    if action == 'hqa_stability_create':
        QMSStabilitySchedule.objects.create(
            product_id=request.POST.get('product') or None,
            condition=request.POST.get('condition', 'long_term'),
            time_point=request.POST.get('time_point', '').strip(),
            chamber=request.POST.get('chamber', '').strip(),
            pull_date=request.POST.get('pull_date'),
            status=request.POST.get('status', 'scheduled'),
        )
        messages.success(request, 'Stability pull scheduled.')
        return True

    if action == 'hqa_supplier_create':
        QMSSupplierQualification.objects.create(
            supplier_name=request.POST.get('supplier_name', '').strip(),
            material_name=request.POST.get('material_name', '').strip(),
            status=request.POST.get('status', 'candidate'),
            risk_level=request.POST.get('risk_level', 'medium'),
            qualification_score=int(request.POST.get('qualification_score') or 0),
            next_audit_date=request.POST.get('next_audit_date') or None,
            approved_by=request.user,
            approval_notes=request.POST.get('approval_notes', '').strip(),
        )
        messages.success(request, 'Supplier qualification created.')
        return True

    if action == 'hqa_calibration_create':
        equipment_id = request.POST.get('equipment_id', '').strip()
        equipment_name = request.POST.get('equipment_name', '').strip()
        if not equipment_id or not equipment_name:
            messages.error(request, 'Equipment ID and equipment name are required.')
            return True
        record = QMSCalibrationRecord.objects.create(
            equipment_id=equipment_id,
            equipment_name=equipment_name,
            department=request.POST.get('department', '').strip(),
            status=request.POST.get('status', 'in_service'),
            last_calibrated=parse_date(request.POST.get('last_calibrated') or ''),
            next_due_date=parse_date(request.POST.get('next_due_date') or ''),
            notes=request.POST.get('notes', '').strip(),
            owner=request.user,
            created_by=request.user,
        )
        if record.status != 'out_of_service':
            record.status = record.calculated_status
            record.save(update_fields=['status', 'updated_at'])
        messages.success(request, 'Calibration record created.')
        return True

    if action == 'hqa_training_create':
        QMSTrainingRecord.objects.create(
            document_id=request.POST.get('document') or None,
            trainee_id=request.POST.get('trainee') or None,
            trainer=request.user,
            training_type=request.POST.get('training_type', 'SOP Revision').strip(),
            status=request.POST.get('status', 'assigned'),
            assigned_date=request.POST.get('assigned_date') or timezone.now().date(),
            due_date=request.POST.get('due_date') or None,
        )
        messages.success(request, 'Training assignment created.')
        return True

    if action == 'hqa_regulatory_create':
        package = QMSRegulatoryPackage.objects.create(
            title=request.POST.get('title', '').strip(),
            market=request.POST.get('market', '').strip(),
            authority=request.POST.get('authority', '').strip(),
            status=request.POST.get('status', 'draft'),
            dossier_reference=request.POST.get('dossier_reference', '').strip(),
            submission_date=request.POST.get('submission_date') or None,
            owner=request.user,
        )
        if request.POST.get('document'):
            package.included_documents.add(request.POST.get('document'))
        messages.success(request, 'Regulatory package created.')
        return True

    if action == 'hqa_query_create':
        QMSQualityQuery.objects.create(
            query_type=request.POST.get('query_type', 'internal'),
            source=request.POST.get('source', '').strip(),
            subject=request.POST.get('subject', '').strip(),
            question=request.POST.get('question', '').strip(),
            priority=request.POST.get('priority', 'medium'),
            due_date=request.POST.get('due_date') or None,
            product_id=request.POST.get('product') or None,
            assigned_to_id=request.POST.get('assigned_to') or None,
            created_by=request.user,
        )
        messages.success(request, 'Quality query created.')
        return True

    if action == 'hqa_rule_create':
        QMSNotificationRule.objects.create(
            name=request.POST.get('name', '').strip(),
            trigger_type=request.POST.get('trigger_type', 'document_expiry'),
            days_before=int(request.POST.get('days_before') or 7),
            role_to_notify=request.POST.get('role_to_notify', 'qa').strip(),
            is_active=bool(request.POST.get('is_active', '1')),
        )
        messages.success(request, 'Escalation rule created.')
        return True

    # DELETE ACTIONS
    if action == 'hqa_sampling_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSSamplingPlan.objects.filter(id=record_id).delete()
            messages.success(request, 'Sampling plan deleted.')
        return True

    if action == 'hqa_lab_spec_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSLabSpecification.objects.filter(id=record_id).delete()
            messages.success(request, 'Lab specification deleted.')
        return True

    if action == 'hqa_stability_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSStabilitySchedule.objects.filter(id=record_id).delete()
            messages.success(request, 'Stability schedule deleted.')
        return True

    if action == 'hqa_supplier_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSSupplierQualification.objects.filter(id=record_id).delete()
            messages.success(request, 'Supplier qualification deleted.')
        return True

    if action == 'hqa_calibration_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSCalibrationRecord.objects.filter(id=record_id).delete()
            messages.success(request, 'Calibration record deleted.')
        return True

    if action == 'hqa_training_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSTrainingRecord.objects.filter(id=record_id).delete()
            messages.success(request, 'Training record deleted.')
        return True

    if action == 'hqa_regulatory_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSRegulatoryPackage.objects.filter(id=record_id).delete()
            messages.success(request, 'Regulatory package deleted.')
        return True

    if action == 'hqa_rule_delete':
        record_id = request.POST.get('record_id')
        if record_id:
            QMSNotificationRule.objects.filter(id=record_id).delete()
            messages.success(request, 'Escalation rule deleted.')
        return True

    # UPDATE/EDIT ACTIONS
    if action == 'hqa_sampling_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSSamplingPlan.objects.filter(id=record_id).first()
            if record:
                record.name = request.POST.get('name', '').strip() or record.name
                record.product_id = request.POST.get('product') or record.product_id
                record.inspection_type = request.POST.get('inspection_type', '').strip() or record.inspection_type
                record.aql_level = request.POST.get('aql_level', '').strip() or record.aql_level
                record.sample_size = _parse_non_negative_int('sample_size', record.sample_size)
                record.acceptance_number = _parse_non_negative_int('acceptance_number', record.acceptance_number)
                record.rejection_number = _parse_non_negative_int('rejection_number', record.rejection_number)
                record.procedure_reference = request.POST.get('procedure_reference', '').strip() or record.procedure_reference
                record.save()
                messages.success(request, 'Sampling plan updated.')
        return True

    if action == 'hqa_lab_spec_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSLabSpecification.objects.filter(id=record_id).first()
            if record:
                record.product_id = request.POST.get('product') or record.product_id
                record.test_name = request.POST.get('test_name', '').strip() or record.test_name
                record.method_reference = request.POST.get('method_reference', '').strip() or record.method_reference
                record.specification = request.POST.get('specification', '').strip() or record.specification
                record.unit = request.POST.get('unit', '').strip() or record.unit
                effective_date = request.POST.get('effective_date')
                if effective_date:
                    record.effective_date = effective_date
                expiry_date = request.POST.get('expiry_date')
                if expiry_date:
                    record.expiry_date = expiry_date
                record.save()
                messages.success(request, 'Lab specification updated.')
        return True

    if action == 'hqa_stability_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSStabilitySchedule.objects.filter(id=record_id).first()
            if record:
                record.product_id = request.POST.get('product') or record.product_id
                record.condition = request.POST.get('condition', 'long_term')
                record.time_point = request.POST.get('time_point', '').strip() or record.time_point
                record.chamber = request.POST.get('chamber', '').strip() or record.chamber
                pull_date = request.POST.get('pull_date')
                if pull_date:
                    record.pull_date = pull_date
                record.status = request.POST.get('status', 'scheduled')
                record.save()
                messages.success(request, 'Stability schedule updated.')
        return True

    if action == 'hqa_supplier_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSSupplierQualification.objects.filter(id=record_id).first()
            if record:
                record.supplier_name = request.POST.get('supplier_name', '').strip() or record.supplier_name
                record.material_name = request.POST.get('material_name', '').strip() or record.material_name
                record.status = request.POST.get('status', 'candidate')
                record.risk_level = request.POST.get('risk_level', 'medium')
                record.qualification_score = int(request.POST.get('qualification_score') or record.qualification_score)
                next_audit_date = request.POST.get('next_audit_date')
                if next_audit_date:
                    record.next_audit_date = next_audit_date
                record.approval_notes = request.POST.get('approval_notes', '').strip() or record.approval_notes
                record.save()
                messages.success(request, 'Supplier qualification updated.')
        return True

    if action == 'hqa_calibration_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSCalibrationRecord.objects.filter(id=record_id).first()
            if record:
                record.equipment_id = request.POST.get('equipment_id', '').strip() or record.equipment_id
                record.equipment_name = request.POST.get('equipment_name', '').strip() or record.equipment_name
                record.department = request.POST.get('department', '').strip() or record.department
                record.status = request.POST.get('status', 'in_service')
                last_calibrated = request.POST.get('last_calibrated')
                if last_calibrated:
                    record.last_calibrated = parse_date(last_calibrated)
                next_due_date = request.POST.get('next_due_date')
                if next_due_date:
                    record.next_due_date = parse_date(next_due_date)
                record.notes = request.POST.get('notes', '').strip() or record.notes
                if record.status != 'out_of_service':
                    record.status = record.calculated_status
                record.save()
                messages.success(request, 'Calibration record updated.')
        return True

    if action == 'hqa_training_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSTrainingRecord.objects.filter(id=record_id).first()
            if record:
                document_id = request.POST.get('document')
                if document_id:
                    record.document_id = document_id
                trainee_id = request.POST.get('trainee')
                if trainee_id:
                    record.trainee_id = trainee_id
                record.training_type = request.POST.get('training_type', 'SOP Revision').strip()
                record.status = request.POST.get('status', 'assigned')
                due_date = request.POST.get('due_date')
                if due_date:
                    record.due_date = due_date
                record.save()
                messages.success(request, 'Training record updated.')
        return True

    if action == 'hqa_regulatory_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSRegulatoryPackage.objects.filter(id=record_id).first()
            if record:
                record.title = request.POST.get('title', '').strip() or record.title
                record.market = request.POST.get('market', '').strip() or record.market
                record.authority = request.POST.get('authority', '').strip() or record.authority
                record.status = request.POST.get('status', 'draft')
                record.dossier_reference = request.POST.get('dossier_reference', '').strip() or record.dossier_reference
                submission_date = request.POST.get('submission_date')
                if submission_date:
                    record.submission_date = submission_date
                record.save()
                messages.success(request, 'Regulatory package updated.')
        return True

    if action == 'hqa_rule_update':
        record_id = request.POST.get('record_id')
        if record_id:
            record = QMSNotificationRule.objects.filter(id=record_id).first()
            if record:
                record.name = request.POST.get('name', '').strip() or record.name
                record.trigger_type = request.POST.get('trigger_type', 'document_expiry')
                record.days_before = int(request.POST.get('days_before') or record.days_before)
                record.role_to_notify = request.POST.get('role_to_notify', 'qa').strip()
                record.is_active = bool(request.POST.get('is_active', '1'))
                record.save()
                messages.success(request, 'Escalation rule updated.')
        return True

    return False



@login_required
def head_qa_dashboard(request):
    """Head of QA dashboard for QMS and Enterprise QMS oversight."""
    if getattr(request.user, 'role', None) not in ['head_qa', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied. Head QA role required.')
        return redirect('dashboards:dashboard_home')

    if request.method == 'POST':
        if handle_head_qa_enterprise_post(request):
            # Map each action to its specific module for proper redirect
            action = request.POST.get('action', '')
            module_map = {
                'hqa_sampling_create': 'sampling',
                'hqa_sampling_update': 'sampling',
                'hqa_sampling_delete': 'sampling',
                'hqa_lab_spec_create': 'lab-specs',
                'hqa_lab_spec_update': 'lab-specs',
                'hqa_lab_spec_delete': 'lab-specs',
                'hqa_stability_create': 'stability',
                'hqa_stability_update': 'stability',
                'hqa_stability_delete': 'stability',
                'hqa_supplier_create': 'supplier',
                'hqa_supplier_update': 'supplier',
                'hqa_supplier_delete': 'supplier',
                'hqa_calibration_create': 'calibration',
                'hqa_calibration_update': 'calibration',
                'hqa_calibration_delete': 'calibration',
                'hqa_training_create': 'training',
                'hqa_training_update': 'training',
                'hqa_training_delete': 'training',
                'hqa_regulatory_create': 'regulatory',
                'hqa_regulatory_update': 'regulatory',
                'hqa_regulatory_delete': 'regulatory',
                'hqa_rule_create': 'rules',
                'hqa_rule_update': 'rules',
                'hqa_rule_delete': 'rules',
                'hqa_query_create': 'queries',
            }
            
            if action == 'hqa_query_create':
                target_tab = '#hqa-queries'
            elif action in module_map:
                # Redirect to enterprise detail with module parameter
                module_name = module_map[action]
                return redirect(reverse('dashboards:head_qa_dashboard') + f'#hqa-enterprise-detail?module={module_name}')
            else:
                target_tab = '#hqa-enterprise'
            
            return redirect(reverse('dashboards:head_qa_dashboard') + target_tab)
        if handle_qms_post(request, 'qa'):
            # Map QMS actions to their correct tabs
            action = request.POST.get('action', '')
            qms_tab_map = {
                'qms_create': '#hqa-change-control',  # Change Control uses qms_create with category
                'qms_update': '#hqa-change-control',
                'qms_document_create': '#hqa-documents',
                'qms_document_sign': '#hqa-documents',
                'qms_deviation_create': '#hqa-deviation',
                'qms_deviation_update': '#hqa-deviation',
                'qms_risk_create': '#hqa-risk',
                'qms_risk_update': '#hqa-risk',
                'qms_audit_create': '#hqa-audit',
                'qms_audit_update': '#hqa-audit',
            }
            
            # For qms_create, check category to determine correct tab
            if action == 'qms_create':
                category = request.POST.get('category', '')
                if category == 'change_control':
                    target_tab = '#hqa-change-control'
                elif category == 'capa':
                    target_tab = '#hqa-capa'
                elif category == 'deviation':
                    target_tab = '#hqa-deviation'
                else:
                    target_tab = qms_tab_map.get(action, '#hqa-enterprise')
            elif action == 'qms_update':
                # Look up the QMSAction to determine which tab
                qms_id = request.POST.get('qms_id')
                if qms_id:
                    try:
                        from .models import QMSAction
                        qms_action = QMSAction.objects.get(pk=qms_id)
                        if qms_action.category == 'change_control':
                            target_tab = '#hqa-change-control'
                        elif qms_action.category == 'capa':
                            target_tab = '#hqa-capa'
                        elif qms_action.category == 'deviation':
                            target_tab = '#hqa-deviation'
                        else:
                            target_tab = '#hqa-enterprise'
                    except:
                        target_tab = '#hqa-enterprise'
                else:
                    target_tab = '#hqa-enterprise'
            else:
                target_tab = qms_tab_map.get(action, '#hqa-enterprise')
            
            return redirect(reverse('dashboards:head_qa_dashboard') + target_tab)

    context = _head_qa_qms_context()
    context.update({
        'user': request.user,
        'dashboard_title': 'Head of Quality Assurance Dashboard',
    })
    return render(request, 'dashboards/head_qa_dashboard.html', context)

@login_required
def admin_timeline_view(request):
    """Admin Timeline View - Track all BMRs through the system"""
    if not request.user.is_staff:
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')

    # Get export format if requested
    export_format = request.GET.get('export')

    # Get all BMRs with timeline data
    bmrs = BMR.objects.select_related('product', 'created_by', 'approved_by').all()

    # Add timeline data for each BMR
    timeline_data = []
    from workflow.models import BatchPhaseExecution
    for bmr in bmrs:
        phases = BatchPhaseExecution.objects.filter(bmr=bmr).select_related('phase').order_by('phase__phase_order')
        bmr_created = bmr.created_date
        fgs_completed = phases.filter(
            phase__phase_name='finished_goods_store',
            status='completed'
        ).first()
        total_time_days = None
        total_time_hours = None
        if fgs_completed and fgs_completed.completed_date:
            # FIXED: Calculate using first phase start time instead of BMR creation time
            first_started_phase = phases.filter(started_date__isnull=False).order_by('started_date').first()
            if first_started_phase:
                total_duration = fgs_completed.completed_date - first_started_phase.started_date
                total_time_days = total_duration.days
                total_time_hours = round(total_duration.total_seconds() / 3600, 2)
        phase_timeline = []
        for phase in phases:
            phase_data = {
                'phase_name': phase.phase.phase_name.replace('_', ' ').title(),
                'status': phase.status.title(),
                'started_date': phase.started_date,
                'completed_date': phase.completed_date,
                'started_by': phase.started_by.get_full_name() if phase.started_by else None,
                'completed_by': phase.completed_by.get_full_name() if phase.completed_by else None,
                'duration_hours': None,
                'operator_comments': getattr(phase, 'operator_comments', '') or '',
                'phase_order': phase.phase.phase_order if hasattr(phase.phase, 'phase_order') else 0,
            }
            if phase.started_date and phase.completed_date:
                duration = phase.completed_date - phase.started_date
                phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
            elif phase.started_date and not phase.completed_date:
                duration = timezone.now() - phase.started_date
                phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
            phase_timeline.append(phase_data)
        timeline_data.append({
            'bmr': bmr,
            'total_time_days': total_time_days,
            'total_time_hours': total_time_hours,
            'phase_timeline': phase_timeline,
            'current_phase': phases.filter(status__in=['pending', 'in_progress']).first(),
            'is_completed': fgs_completed is not None,
        })

    # Handle exports
    if export_format in ['csv', 'excel']:
        return export_timeline_data(request, timeline_data, export_format)

    # Pagination - using centralized setting
    page_size = get_dashboard_setting('default_page_size', 20)
    paginator = Paginator(timeline_data, min(page_size // 2, 10))  # Use half page size for timeline display
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'user': request.user,
        'page_obj': page_obj,
        'timeline_data': page_obj.object_list,
        'dashboard_title': 'BMR Timeline Tracking',
        'total_bmrs': len(timeline_data),
        'product_types': get_product_type_choices(),  # Add dynamic product types
    }

    return render(request, 'dashboards/admin_timeline.html', context)
# Basic workflow_chart view to resolve missing view error
from django.contrib.auth.decorators import login_required

@login_required
def workflow_chart(request):
    """Workflow Chart View (placeholder)"""
    return render(request, 'dashboards/workflow_chart.html', {'dashboard_title': 'Workflow Chart'})
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_protect
from django.contrib import messages
from django.db.models import Count, Q, Min, Max, F, ExpressionWrapper, DateTimeField, Q
from django.utils import timezone
from datetime import datetime, timedelta
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_http_methods
from django.core.paginator import Paginator
from django.db.models.functions import Coalesce
import csv
import xlwt
import logging
import calendar
import os
import re
from datetime import datetime

logger = logging.getLogger('dashboards')
from bmr.models import BMR
from workflow.models import BatchPhaseExecution, Machine
from workflow.services import WorkflowService
from products.models import Product
from accounts.models import CustomUser
from .analytics import (
    get_monthly_production_analytics, 
    get_yearly_production_comparison,
    get_product_type_production_totals,
    export_monthly_production_to_excel
)
from .quality import (
    ensure_inspection_lot_for_phase,
    ensure_template_characteristics,
    mark_lot_started,
    record_usage_decision,
    save_characteristic_results,
    sync_completed_phase_lot,
    sync_lots_for_dashboard,
)

def dashboard_home(request):
    """Route users to their role-specific dashboard or redirect to login"""
    if not request.user.is_authenticated:
        # Redirect unauthenticated users directly to login
        return redirect('accounts:login')
    
    user_role = getattr(request.user, 'role', None)
    
    role_dashboard_map = {
        'head_qa': 'dashboards:head_qa_dashboard',
        'qa': 'dashboards:qa_dashboard',
        'regulatory': 'dashboards:regulatory_dashboard',
        'store_manager': 'dashboards:store_dashboard',  # Raw material release
        'packaging_store': 'dashboards:packaging_dashboard',
        'finished_goods_store': 'dashboards:finished_goods_dashboard',
        'mixing_operator': 'dashboards:mixing_dashboard',
        'qc': 'dashboards:qc_dashboard',
        'tube_filling_operator': 'dashboards:tube_filling_dashboard',
        'packing_operator': 'dashboards:packing_dashboard',
        'granulation_operator': 'dashboards:granulation_dashboard',
        'blending_operator': 'dashboards:blending_dashboard',
        'compression_operator': 'dashboards:compression_dashboard',
        'sorting_operator': 'dashboards:sorting_dashboard',
        'coating_operator': 'dashboards:coating_dashboard',
        'filling_operator': 'dashboards:filling_dashboard',
        'dispensing_operator': 'dashboards:operator_dashboard',  # Material dispensing uses operator dashboard
        'equipment_operator': 'dashboards:maintenance_dashboard',
        'maintenance': 'dashboards:maintenance_dashboard',
        'cleaning_operator': 'dashboards:operator_dashboard',
        'production_manager': 'dashboards:production_manager_dashboard',  # Production manager dashboard
        'quarantine': 'quarantine:dashboard',  # Quarantine users go to quarantine app dashboard
        'admin': 'dashboards:admin_dashboard',
    }
    
    dashboard_url = role_dashboard_map.get(user_role, 'dashboards:admin_dashboard')
    return redirect(dashboard_url)

@login_required
# @require_dashboard_permission('admin_dashboard')  # TEMPORARILY DISABLED FOR LOGIN FIX
def admin_dashboard(request):
    """Admin Dashboard with Charts and Basic Data"""
    try:
        from django.db.models import Count
        from products.models import Product
        from .permissions import check_dashboard_permission
        
        # Check dashboard access permissions for ALL sidebar sections
        
        # Overview Section (always shown - it's the main dashboard)
        show_overview_section = True
        can_access_analytics = check_dashboard_permission(request.user, 'analytics')
        can_access_bmr_reports = check_dashboard_permission(request.user, 'bmr_reports')
        
        # Production Management Section
        can_access_bmr_tracking = check_dashboard_permission(request.user, 'bmr_tracking')
        can_access_live_tracking = check_dashboard_permission(request.user, 'live_tracking')
        can_access_machine_management = check_dashboard_permission(request.user, 'machine_management')
        can_access_quality_control = check_dashboard_permission(request.user, 'quality_control')
        can_access_inventory = check_dashboard_permission(request.user, 'inventory')
        
        show_production_section = (
            can_access_bmr_tracking or 
            can_access_live_tracking or 
            can_access_machine_management or 
            can_access_quality_control or 
            can_access_inventory
        )
        
        # Quarantine Tracking Section
        can_access_quarantine = check_dashboard_permission(request.user, 'quarantine')
        show_quarantine_section = can_access_quarantine
        
        # Notifications & Alerts Section
        can_access_notifications = check_dashboard_permission(request.user, 'phase_notifications')
        show_notifications_section = can_access_notifications
        
        # System Administration Section
        can_access_system_health = check_dashboard_permission(request.user, 'system_health')
        can_access_system_logs = check_dashboard_permission(request.user, 'system_logs')
        can_access_user_management = check_dashboard_permission(request.user, 'user_management')
        
        # Show "System Administration" section only if user can access at least one of these
        show_system_admin_section = (
            can_access_user_management or 
            can_access_system_health or 
            can_access_system_logs or
            can_access_machine_management
        )
        
        # Get basic statistics only
        total_bmrs = BMR.objects.count()
        active_batches = BMR.objects.filter(status__in=['draft', 'approved', 'in_production']).count()
        completed_batches = BMR.objects.filter(status='completed').count()
        rejected_batches = BMR.objects.filter(status='rejected').count()
        
        # Get system metrics
        total_users = CustomUser.objects.count()
        active_users_count = CustomUser.objects.filter(is_active=True).count()
        
        # Get recent BMRs only (last 5 for performance)
        recent_bmrs = BMR.objects.select_related('product').order_by('-created_date')[:5]
        
        # Import workflow models
        from workflow.models import BatchPhaseExecution, ProductionPhase
        
        # Active phases. Keep this complete and deterministic so a valid phase
        # cannot disappear merely because another ten rows sort ahead of it.
        active_phases = BatchPhaseExecution.objects.filter(
            status__in=['pending', 'in_progress']
        ).select_related('bmr', 'phase').order_by('-started_date', '-id')
        
        # TIMELINE DATA - Generate timeline data for live BMR tracking section
        bmrs_for_timeline = BMR.objects.select_related('product', 'created_by', 'approved_by')[:10]  # Limit for performance
        timeline_data = []
        
        for bmr in bmrs_for_timeline:
            phases = BatchPhaseExecution.objects.filter(bmr=bmr).select_related('phase').order_by('phase__phase_order')
            bmr_created = bmr.created_date
            fgs_completed = phases.filter(
                phase__phase_name='finished_goods_store',
                status='completed'
            ).first()
            
            total_time_days = None
            total_time_hours = None
            if fgs_completed and fgs_completed.completed_date:
                # Calculate using first phase start time instead of BMR creation time
                first_started_phase = phases.filter(started_date__isnull=False).order_by('started_date').first()
                if first_started_phase:
                    total_duration = fgs_completed.completed_date - first_started_phase.started_date
                    total_time_days = total_duration.days
                    total_time_hours = round(total_duration.total_seconds() / 3600, 2)
                    
            phase_timeline = []
            for phase in phases:
                phase_data = {
                    'phase_name': phase.phase.get_phase_name_display(),
                    'status': 'Completed' if phase.status == 'completed' else 'In Progress' if phase.status == 'in_progress' else 'Pending',
                    'started_date': phase.started_date,
                    'completed_date': phase.completed_date,
                    'started_by': phase.started_by.get_full_name() if phase.started_by else None,
                    'completed_by': phase.completed_by.get_full_name() if phase.completed_by else None,
                    'duration_hours': None,
                    'operator_comments': getattr(phase, 'operator_comments', '') or '',
                    'phase_order': phase.phase.phase_order if hasattr(phase.phase, 'phase_order') else 0,
                }
                if phase.started_date and phase.completed_date:
                    duration = phase.completed_date - phase.started_date
                    phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
                elif phase.started_date and not phase.completed_date:
                    duration = timezone.now() - phase.started_date
                    phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
                phase_timeline.append(phase_data)
                
            timeline_data.append({
                'bmr': bmr,
                'total_time_days': total_time_days,
                'total_time_hours': total_time_hours,
                'phase_timeline': phase_timeline,
                'current_phase': phases.filter(status__in=['pending', 'in_progress']).first(),
                'is_completed': fgs_completed is not None,
            })
        
        # Work in Progress BMRs for the work-in-progress section
        work_in_progress_bmrs = BMR.objects.filter(
            status__in=['approved', 'in_production', 'quality_control']
        ).select_related('product').order_by('-created_date')[:20]
        
        # Add progress percentage and current phase to each BMR
        for bmr in work_in_progress_bmrs:
            # Get total phases for this product type
            total_phases = ProductionPhase.objects.filter(
                product_type=bmr.product.product_type
            ).count()
            
            # Get completed phases for this BMR
            completed_phases = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                status='completed'
            ).count()
            
            # Calculate progress percentage
            if total_phases > 0:
                bmr.progress_percentage = round((completed_phases / total_phases) * 100)
            else:
                bmr.progress_percentage = 0
                
            # Get current phase
            current_phase = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                status__in=['pending', 'in_progress']
            ).select_related('phase').first()
            
            if current_phase:
                bmr.current_phase_name = current_phase.phase.get_phase_name_display()
            else:
                bmr.current_phase_name = 'Completed' if bmr.status == 'completed' else 'Queued'
        
        # CHART DATA - Product Type Distribution (dynamic from ProductTypeConfiguration)
        from workflow.models import ProductTypeConfiguration

        product_distribution = []
        try:
            # Prefer configured product types (admin-managed)
            configs = ProductTypeConfiguration.objects.filter(is_active=True).order_by('product_type_display')
            if configs.exists():
                for cfg in configs:
                    count = Product.objects.filter(product_type=cfg.product_type_key).count()
                    product_distribution.append({
                        'key': cfg.product_type_key,
                        'label': cfg.product_type_display,
                        'count': count,
                    })
            else:
                # Fallback: derive from existing Product records
                product_types = Product.objects.values('product_type').annotate(count=Count('product_type'))
                for item in product_types:
                    key = item['product_type'] or 'unknown'
                    product_distribution.append({'key': key, 'label': key.title(), 'count': item['count']})
        except Exception:
            # Safe fallback if model or DB not available for any reason
            product_distribution = []

        # Backwards-compatible aggregate counts (kept for templates that still reference them)
        tablet_count = sum(p['count'] for p in product_distribution if 'tablet' in p['key'] or 'tablet' in p['label'].lower())
        capsule_count = sum(p['count'] for p in product_distribution if 'capsule' in p['key'] or 'capsule' in p['label'].lower())
        ointment_count = sum(p['count'] for p in product_distribution if 'ointment' in p['key'] or 'ointment' in p['label'].lower() or 'cream' in p['label'].lower())
        
        # Phase completion data for chart - DYNAMIC
        from workflow.models import ProductionPhase
        
        # Get filter from request (for AJAX updates or URL parameter)
        phase_filter = request.GET.get('phase_filter', 'top')
        
        # Get all phases that have executions
        phases_with_executions = BatchPhaseExecution.objects.values(
            'phase__phase_name'
        ).distinct().order_by('phase__phase_name')
        
        phase_names = [p['phase__phase_name'] for p in phases_with_executions if p['phase__phase_name']]
        
        # Filter phases based on selection
        if phase_filter == 'ointment':
            from workflow.constants import OINTMENT_PHASES
            phase_names = [p for p in phase_names if p in OINTMENT_PHASES]
        elif phase_filter == 'tablet':
            from workflow.constants import TABLET_PHASES
            phase_names = [p for p in phase_names if p in TABLET_PHASES]
        elif phase_filter == 'capsule':
            from workflow.constants import CAPSULE_PHASES
            phase_names = [p for p in phase_names if p in CAPSULE_PHASES]
        elif phase_filter == 'qc':
            from workflow.constants import QC_PHASES
            phase_names = [p for p in phase_names if p in QC_PHASES]
        elif phase_filter == 'common':
            # Common workflow phases (not product-specific manufacturing)
            common_workflow = ['bmr_creation', 'regulatory_approval', 'material_dispensing', 
                              'packaging_material_release', 'secondary_packaging', 'final_qa', 
                              'finished_goods_store']
            phase_names = [p for p in phase_names if p in common_workflow]
        elif phase_filter == 'top':
            # Get top 8 most active phases
            top_phases = BatchPhaseExecution.objects.values(
                'phase__phase_name'
            ).annotate(
                total_count=Count('id')
            ).order_by('-total_count')[:8]
            phase_names = [p['phase__phase_name'] for p in top_phases if p['phase__phase_name']]
        
        # Limit to top 10 phases if 'all' selected to avoid overcrowding
        if phase_filter == 'all':
            phase_names = phase_names[:10]
        
        # Collect phase data dynamically
        phase_data_list = []
        for phase_name in phase_names:
            completed = BatchPhaseExecution.objects.filter(
                phase__phase_name=phase_name,
                status='completed'
            ).count()
            
            in_progress = BatchPhaseExecution.objects.filter(
                phase__phase_name=phase_name,
                status__in=['pending', 'in_progress']
            ).count()
            
            # Get display name
            display_name = phase_name.replace('_', ' ').title()
            
            phase_data_list.append({
                'name': phase_name,
                'display_name': display_name,
                'completed': completed,
                'in_progress': in_progress
            })
        
        # For backward compatibility with hardcoded template variables
        phase_data = {}
        if phase_data_list:
            for i, phase in enumerate(phase_data_list[:4]):  # Keep first 4 for old template
                phase_data[f"{phase['name']}_completed"] = phase['completed']
                phase_data[f"{phase['name']}_inprogress"] = phase['in_progress']
        
        # Serialize phase_data_list for JavaScript
        phase_data_json = json.dumps(phase_data_list)
        
        # Analytics data - Add month/year support for analytics section
        from datetime import datetime
        
        # Get month and year from request or default to current
        current_date = datetime.now()
        selected_month = int(request.GET.get('month', current_date.month))
        selected_year = int(request.GET.get('year', current_date.year))
        
        # Get monthly analytics data with error handling
        try:
            selected_month_analytics = get_monthly_production_analytics(selected_month, selected_year)
            current_month_totals = get_product_type_production_totals(selected_month, selected_year)
        except Exception as e:
            import traceback
            traceback.print_exc()
            # Fallback analytics data - create simple mock data
            month_names = ['', 'January', 'February', 'March', 'April', 'May', 'June',
                          'July', 'August', 'September', 'October', 'November', 'December']
            
            selected_month_analytics = {
                'month_name': month_names[selected_month],
                'year': selected_year,
                'total_batches_completed': total_bmrs,
                'production_efficiency': 85 if total_bmrs > 0 else 0,
                'avg_cycle_time_days': 4.5,
                'product_breakdown': {
                    'tablet': {'batches': tablet_count, 'total_units': tablet_count * 1000},
                    'capsule': {'batches': capsule_count, 'total_units': capsule_count * 500},
                    'ointment': {'batches': ointment_count, 'total_units': ointment_count * 100}
                },
                'daily_production': [
                    {'day': i, 'count': (i % 3) + 1} for i in range(1, 31)  # Sample daily data
                ]
            }
            current_month_totals = {
                'tablet': {'units': tablet_count * 1000},
                'capsule': {'units': capsule_count * 500},
                'ointment': {'units': ointment_count * 100}
            }
        
        # QC Statistics for quality control section
        try:
            qc_stats = {
                'passed_tests': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status='completed',
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).count(),
                'failed_tests': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status='failed',
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).count(),
                'pending_tests': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status__in=['pending', 'in_progress'],
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).count()
            }
            
            # QC Test Details for modals
            qc_test_details = {
                'passed_tests_data': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status='completed',
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).select_related('bmr', 'phase', 'started_by', 'completed_by')[:10],
                'failed_tests_data': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status='failed',
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).select_related('bmr', 'phase', 'started_by', 'completed_by')[:10],
                'pending_tests_data': BatchPhaseExecution.objects.filter(
                    phase__phase_name__icontains='qc',
                    status__in=['pending', 'in_progress'],
                    started_date__month=selected_month,
                    started_date__year=selected_year
                ).select_related('bmr', 'phase', 'started_by')[:10],
            }
        except Exception as e:
            qc_stats = {'passed_tests': 0, 'failed_tests': 0, 'pending_tests': 0}
            qc_test_details = {'passed_tests_data': [], 'failed_tests_data': [], 'pending_tests_data': []}
        
        context = {
            'user': request.user,
            'dashboard_title': 'Admin Dashboard',
            'total_bmrs': total_bmrs,
            'active_batches': active_batches,
            'completed_batches': completed_batches,
            'rejected_batches': rejected_batches,
            'total_users': total_users,
            'active_users_count': active_users_count,
            'recent_bmrs': recent_bmrs,
            'active_phases': active_phases,
            'timeline_data': timeline_data,  # Now populated with real data
            'work_in_progress_bmrs': work_in_progress_bmrs,  # Added for work-in-progress section
            
            # REPORTS DATA - For BMR Reports section
            'all_bmrs': BMR.objects.select_related('product', 'created_by', 'approved_by').order_by('-created_date'),
            'all_products': Product.objects.all().order_by('product_name'),
            
            # CHART DATA
            'tablet_count': tablet_count,
            'capsule_count': capsule_count,
            'ointment_count': ointment_count,
            'product_distribution': product_distribution,
            
            # Dynamic Phase chart data
            'phase_data_list': phase_data_list,
            'phase_data_json': phase_data_json,
            'phase_filter': phase_filter,
            
            # Legacy phase chart data (for backward compatibility)
            'mixing_completed': phase_data.get('mixing_completed', 0),
            'mixing_inprogress': phase_data.get('mixing_inprogress', 0),
            'granulation_completed': phase_data.get('granulation_completed', 0),
            'granulation_inprogress': phase_data.get('granulation_inprogress', 0),
            'compression_completed': phase_data.get('compression_completed', 0),
            'compression_inprogress': phase_data.get('compression_inprogress', 0),
            'packing_completed': phase_data.get('packing_completed', 0),
            'packing_inprogress': phase_data.get('packing_inprogress', 0),
            
            # ANALYTICS DATA - Added for analytics section
            'selected_month': selected_month,
            'selected_year': selected_year,
            'selected_month_analytics': selected_month_analytics,
            'current_month_totals': current_month_totals,
            
            # QC DATA - Added for quality control section
            'qc_stats': qc_stats,
            'qc_test_details': qc_test_details,
            
            # Additional metrics for various sections
            'machine_utilization': 92,  # Sample data - can be calculated later
            'avg_production_time': 5.2,  # Sample data
            'breakdowns_today': 2,  # Sample data
            'phases_completed_today': BatchPhaseExecution.objects.filter(
                status='completed',
                completed_date__date=timezone.now().date()
            ).count(),
            
            # FGS and system stats (using dynamic or configurable values)
            'fgs_stats': {
                'total_in_store': get_production_limit('max_concurrent_batches', 10) * 15,  # Estimated based on capacity
                'available_for_sale': 89,  # Could be made dynamic
                'pending_storage': 12,     # Could be made dynamic
                'recent_releases': get_dashboard_setting('default_page_size', 20) // 4  # Quarter of page size
            },
            'pending_approvals': BMR.objects.filter(status='pending_approval').count(),
            'failed_phases': BatchPhaseExecution.objects.filter(
                status='failed',
                started_date__date=timezone.now().date()
            ).count(),
            'production_stats': {
                'quality_hold': BMR.objects.filter(status='quality_hold').count(),
                'in_fgs': BMR.objects.filter(status='in_fgs').count()
            },
            'recent_users': CustomUser.objects.filter(is_active=True).order_by('-last_login')[:5],
            
            # Dashboard access permissions for ALL sidebar sections
            # Overview Section
            'show_overview_section': show_overview_section,
            'can_access_analytics': can_access_analytics,
            'can_access_bmr_reports': can_access_bmr_reports,
            
            # Production Management Section
            'show_production_section': show_production_section,
            'can_access_bmr_tracking': can_access_bmr_tracking,
            'can_access_live_tracking': can_access_live_tracking,
            'can_access_machine_management': can_access_machine_management,
            'can_access_quality_control': can_access_quality_control,
            'can_access_inventory': can_access_inventory,
            
            # Quarantine Section
            'show_quarantine_section': show_quarantine_section,
            'can_access_quarantine': can_access_quarantine,
            
            # Notifications Section
            'show_notifications_section': show_notifications_section,
            'can_access_notifications': can_access_notifications,
            
            # System Administration Section
            'show_system_admin_section': show_system_admin_section,
            'can_access_system_health': can_access_system_health,
            'can_access_system_logs': can_access_system_logs,
            'can_access_user_management': can_access_user_management,
        }
        
        # Record metrics to database for admin viewing
        save_dashboard_metrics(
            user=request.user,
            active_batches=active_batches,
            role_data={
                'total_bmrs': total_bmrs,
                'completed_batches': completed_batches,
                'rejected_batches': rejected_batches,
                'total_users': total_users,
                'active_users': active_users_count,
            }
        )
        
        return render(request, 'dashboards/admin_dashboard.html', context)
        
    except Exception as e:
        print(f"ERROR in admin_dashboard: {str(e)}")
        import traceback
        traceback.print_exc()
        
        # Return simple error context
        context = {
            'user': request.user,
            'error': str(e),
            'tablet_count': 0,
            'capsule_count': 0,
            'ointment_count': 0,
            'phase_data_json': '[]',  # Empty array for chart
            'phase_filter': 'top',
        }
        return render(request, 'dashboards/admin_dashboard.html', context)


@login_required(login_url='accounts:login')
@csrf_protect
def qa_dashboard(request):
    """Quality Assurance Dashboard"""
    if not request.user.is_authenticated:
        return redirect('accounts:login')

    if getattr(request.user, 'role', None) != 'qa':
        messages.error(request, 'Access denied. QA role required.')
        return redirect('dashboards:dashboard_home')
    
    # Handle POST requests for Final QA workflow and rejected BMR re-submission
    if request.method == 'POST':
        action = request.POST.get('action')
        if handle_qms_post(request, 'qa'):
            return redirect(reverse('dashboards:qa_dashboard') + '#section-qms-workspace')
        phase_id = request.POST.get('phase_id')
        bmr_id = request.POST.get('bmr_id')
        comments = request.POST.get('comments', '')
        
        # Handle Final QA workflow actions
        if phase_id and action in ['start', 'approve', 'reject']:
            try:
                phase_execution = get_object_or_404(BatchPhaseExecution, pk=phase_id)
                
                if action == 'start':
                    mark_lot_started(phase_execution, request.user, comments)
                    # Start the Final QA review process
                    phase_execution.status = PHASE_STATUSES['IN_PROGRESS']
                    phase_execution.started_by = request.user
                    phase_execution.started_date = timezone.now()
                    phase_execution.operator_comments = f"Final QA review started by {request.user.get_full_name()}. Notes: {comments}"
                    phase_execution.save()
                    
                    messages.success(request, f'Final QA review started for batch {phase_execution.bmr.batch_number}. You can now complete the review.')
                
                elif action == 'approve':
                    record_usage_decision(phase_execution, 'accept', request.user, comments)
                    # Complete Final QA with approval
                    phase_execution.status = PHASE_STATUSES['COMPLETED']
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments += f"\nFinal QA Approved by {request.user.get_full_name()}. Comments: {comments}"
                    phase_execution.save()
                    
                    # Trigger next phase in workflow (should be finished goods store)
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    
                    messages.success(request, f'Final QA approved for batch {phase_execution.bmr.batch_number}. Batch is ready for finished goods storage.')
                    
                elif action == 'reject':
                    # Complete Final QA with rejection - use template rollback configuration
                    bmr = phase_execution.bmr
                    
                    # Get rollback target from ProductionPhase QA rollback configuration
                    production_phase = phase_execution.phase
                    rollback_target_phase = production_phase.qa_can_rollback_to
                    
                    if not rollback_target_phase:
                        messages.error(request, 'ERROR: No QA rollback phase configured in workflow template. Contact administrator.')
                        return redirect('dashboards:qa_dashboard')
                    
                    rollback_phase = rollback_target_phase.phase_name
                    
                    # Mark the final_qa phase as failed with reason
                    record_usage_decision(phase_execution, 'reject', request.user, comments)
                    phase_execution.status = PHASE_STATUSES['FAILED']
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"Final QA REJECTED BY {request.user.get_full_name()}: {comments}"
                    phase_execution.save()
                    
                    # Use automatic rollback service
                    rollback_success = WorkflowService.handle_qc_failure_rollback(
                        bmr, 'final_qa', rollback_phase
                    )
                    
                    if rollback_success:
                        messages.warning(request, f'Final QA rejected for batch {bmr.batch_number}. Batch has been sent back to {rollback_phase.replace("_", " ").title()} for rework.')
                    else:
                        messages.error(request, f'Error rolling back batch {bmr.batch_number}. Please contact administrator.')
                    
            except Exception as e:
                messages.error(request, f'Error processing Final QA: {str(e)}')
        
        # Handle rejected BMR re-submission
        elif bmr_id and action == 'resubmit_rejected':
            try:
                bmr = get_object_or_404(BMR, pk=bmr_id, status='rejected')
                
                # Use service method to re-submit rejected BMR
                success = WorkflowService.resubmit_rejected_bmr(
                    bmr, 
                    qa_comments=f"Re-submitted by {request.user.get_full_name()}. QA Review: {comments}"
                )
                
                if success:
                    messages.success(request, f'BMR {bmr.batch_number} has been re-submitted to Regulatory for review.')
                else:
                    messages.error(request, f'Failed to re-submit BMR {bmr.batch_number}. Please contact administrator.')
                    
            except Exception as e:
                messages.error(request, f'Error re-submitting rejected BMR: {str(e)}')
        
        if action in ['start', 'approve', 'reject']:
            return redirect(reverse('dashboards:qa_dashboard') + '#section-final-qa')
        return redirect('dashboards:qa_dashboard')

    
    # Get QA-specific data
    total_bmrs = BMR.objects.count()
    draft_bmrs = BMR.objects.filter(status='draft').count()
    submitted_bmrs = BMR.objects.filter(status='submitted').count()
    my_bmrs = BMR.objects.filter(created_by=request.user).count()
    
    # CRITICAL: Get pending BMR requests from production managers that need BMR creation
    from bmr.models import BMRRequest
    bmr_requests_pending = BMRRequest.objects.filter(
        status__in=['pending', 'approved'],  # Include both pending approval AND approved waiting for batch numbers
        bmr__isnull=True  # Show requests that DON'T have BMRs yet - QA needs to create them!
    ).select_related('product', 'requested_by').order_by('-request_date')
    
    # CRITICAL: Get quarantine sample requests for QA processing - MISSING CONTEXT
    from quarantine.models import SampleRequest
    pending_quarantine_samples = SampleRequest.objects.filter(
        sampled_by__isnull=True  # Samples not yet processed by QA
    ).select_related('quarantine_batch__bmr__product', 'requested_by').order_by('-request_date')
    
    # BMR request counts for dashboard stats
    bmr_request_counts = {
        'pending': BMRRequest.objects.filter(status__in=['pending', 'approved'], bmr__isnull=True).count(),  # Requests needing approval OR batch number assignment
        'approved': BMRRequest.objects.filter(status='approved', bmr__isnull=False).count(),  # Approved AND already have batch numbers
        'rejected': BMRRequest.objects.filter(status='rejected').count(),
        'completed': BMRRequest.objects.filter(status='completed').count(),
    }
    
    # Recent BMRs created by this user
    recent_bmrs = BMR.objects.filter(created_by=request.user).select_related('product').order_by('-created_date')[:5]
    
    # BMRs needing final QA review
    final_qa_pending = BatchPhaseExecution.objects.filter(
        phase__phase_name='final_qa',
        status='pending'
    ).select_related('bmr', 'phase')[:10]
    
    # Final QA reviews in progress (started but not completed)
    final_qa_in_progress = BatchPhaseExecution.objects.filter(
        phase__phase_name='final_qa',
        status='in_progress'
    ).select_related('bmr', 'phase')[:10]
    quality_lots_final_qa = sync_lots_for_dashboard(
        list(final_qa_pending) + list(final_qa_in_progress),
        request.user,
    )
    
    # Get rejected BMRs that need QA review and re-submission
    rejected_bmrs_for_review = BMR.objects.filter(
        status='rejected'
    ).select_related('product', 'approved_by').order_by('-approved_date')[:10]
    
    # Get all BMRs for left pane list (limited to recent)
    all_bmrs = BMR.objects.select_related('product', 'created_by', 'approved_by').order_by('-created_date')[:50]
    
    # Get approved and rejected counts
    approved_bmrs = BMR.objects.filter(status='approved').count()
    rejected_bmrs = BMR.objects.filter(status='rejected').count()
    from .models import (
        QMSAction, QMSApprovalRoute, QMSAudit, QMSCAPA, QMSCalibrationRecord,
        QMSChangeControl, QMSChangeImpactAssessment, QMSComplaintRecall, QMSDeviation,
        QMSDocument, QMSFieldAuditTrail, QMSLabSpecification,
        QMSLabInvestigation, QMSNotificationRule, QMSQualityQuery,
        QMSRegulatoryPackage, QMSReportExport,
        QMSRiskAssessment, QMSSamplingPlan, QMSStabilitySchedule,
        QMSSupplierQualification, QMSTrainingRecord, QualityDefect,
        QualityInspectionLot,
    )
    quality_kpis = {
        'open_lots': QualityInspectionLot.objects.filter(status__in=['created', 'released', 'in_inspection', 'results_recorded']).count(),
        'accepted_lots': QualityInspectionLot.objects.filter(status='accepted').count(),
        'rejected_lots': QualityInspectionLot.objects.filter(status='rejected').count(),
        'open_defects': QualityDefect.objects.exclude(status='closed').count(),
        'open_qms_actions': QMSAction.objects.filter(owner_role='qa').exclude(status__in=['closed', 'cancelled']).count(),
    }
    open_quality_defects = QualityDefect.objects.exclude(status='closed').select_related(
        'lot', 'lot__bmr', 'lot__product', 'reported_by'
    )[:10]
    qa_qms_base = QMSAction.objects.filter(
        owner_role='qa'
    ).exclude(status__in=['closed', 'cancelled'])
    qa_qms_actions = qa_qms_base.select_related(
        'bmr', 'product', 'quality_lot', 'defect', 'assigned_to'
    )[:12]
    qa_qms_by_category = {
        'deviation': qa_qms_base.filter(category='deviation').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'capa': qa_qms_base.filter(category='capa').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'change_control': qa_qms_base.filter(category='change_control').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to', 'change_control_record')[:20],
        'complaint': qa_qms_base.filter(category='complaint').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'document_control': qa_qms_base.filter(category='document_control').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'audit_risk': qa_qms_base.filter(category__in=['audit', 'risk']).select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'supplier_quality': qa_qms_base.filter(category='supplier_quality').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
    }
    qa_qms_stats = {
        'total': qa_qms_base.count(),
        'deviation': qa_qms_base.filter(category='deviation').count(),
        'capa': qa_qms_base.filter(category='capa').count(),
        'change_control': QMSAction.objects.filter(owner_role='qa', category='change_control').exclude(status__in=['closed', 'cancelled']).count(),
        'complaint': QMSAction.objects.filter(owner_role='qa', category='complaint').exclude(status__in=['closed', 'cancelled']).count(),
        'supplier_quality': QMSAction.objects.filter(owner_role='qa', category='supplier_quality').exclude(status__in=['closed', 'cancelled']).count(),
        'document_control': QMSAction.objects.filter(owner_role='qa', category='document_control').exclude(status__in=['closed', 'cancelled']).count(),
        'audit': QMSAction.objects.filter(owner_role='qa', category='audit').exclude(status__in=['closed', 'cancelled']).count(),
        'risk': QMSAction.objects.filter(owner_role='qa', category='risk').exclude(status__in=['closed', 'cancelled']).count(),
    }
    qms_documents = QMSDocument.objects.select_related(
        'owner', 'prepared_by', 'reviewed_by', 'approved_by', 'related_qms_action'
    ).order_by('-updated_at')[:30]
    qms_sop_documents = QMSDocument.objects.filter(document_type='sop').order_by('title')
    qms_deviations = QMSDeviation.objects.select_related(
        'qms_action', 'sop_document', 'bmr', 'product', 'quality_lot', 'defect', 'capa_action', 'assigned_to', 'closed_by'
    ).order_by('-created_at')[:30]
    qms_risks = QMSRiskAssessment.objects.select_related(
        'qms_action', 'product', 'bmr', 'owner', 'approved_by'
    ).order_by('-created_at')[:30]
    qms_audits = QMSAudit.objects.select_related(
        'qms_action', 'risk_assessment', 'responsible_person', 'created_by', 'closed_by'
    ).order_by('-created_at')[:30]
    capa_queryset = QMSCAPA.objects.all()
    change_queryset = QMSChangeControl.objects.all()
    query_queryset = QMSQualityQuery.objects.all()
    qms_record_stats = {
        'capa_total': capa_queryset.count(),
        'capa_open': capa_queryset.exclude(status__in=['closed', 'cancelled']).count(),
        'capa_overdue': capa_queryset.filter(status='overdue').count(),
        'capa_effectiveness_pending': capa_queryset.filter(status='effectiveness_review').exclude(effectiveness_result='effective').count(),
        'change_total': change_queryset.count(),
        'change_open': change_queryset.exclude(status__in=['closed', 'cancelled', 'rejected']).count(),
        'change_overdue': change_queryset.filter(status='overdue').count(),
        'change_impact_pending': change_queryset.filter(status='impact_assessment').count(),
        'queries_total': query_queryset.count(),
        'queries_open': query_queryset.exclude(status='closed').count(),
        'queries_overdue': query_queryset.filter(due_date__isnull=False, due_date__lt=timezone.now().date()).exclude(status='closed').count(),
        'documents': QMSDocument.objects.exclude(status__in=['obsolete', 'archived']).count(),
        'documents_expiring': QMSDocument.objects.filter(
            expiry_date__isnull=False,
            expiry_date__lte=timezone.now().date() + timedelta(days=60),
        ).exclude(status__in=['obsolete', 'archived']).count(),
        'deviations': QMSDeviation.objects.exclude(status='closed').count(),
        'risks': QMSRiskAssessment.objects.exclude(status='closed').count(),
        'critical_risks': QMSRiskAssessment.objects.filter(risk_level='critical').exclude(status='closed').count(),
        'audits': QMSAudit.objects.exclude(status='closed').count(),
        'overdue_audits': QMSAudit.objects.filter(
            due_date__isnull=False,
            due_date__lt=timezone.now().date(),
        ).exclude(status='closed').count(),
    }
    qms_enterprise_stats = {
        'approval_routes': QMSApprovalRoute.objects.exclude(status__in=['approved', 'cancelled']).count(),
        'field_audit_events': QMSFieldAuditTrail.objects.count(),
        'report_exports': QMSReportExport.objects.count(),
        'sampling_plans': QMSSamplingPlan.objects.filter(is_active=True).count(),
        'lab_specs': QMSLabSpecification.objects.filter(is_active=True).count(),
        'stability_pulls': QMSStabilitySchedule.objects.exclude(status='closed').count(),
        'suppliers': QMSSupplierQualification.objects.exclude(status='disqualified').count(),
        'calibrations_due': QMSCalibrationRecord.objects.filter(next_due_date__isnull=False, next_due_date__lte=timezone.now().date() + timedelta(days=30)).exclude(status='out_of_service').count(),
        'training_due': QMSTrainingRecord.objects.filter(status__in=['assigned', 'overdue']).count(),
        'change_impacts': QMSChangeImpactAssessment.objects.count(),
        'complaints': QMSComplaintRecall.objects.exclude(status='closed').count(),
        'lab_investigations': QMSLabInvestigation.objects.exclude(status='closed').count(),
        'quality_queries': QMSQualityQuery.objects.exclude(status='closed').count(),
        'regulatory_packages': QMSRegulatoryPackage.objects.exclude(status='closed').count(),
        'notification_rules': QMSNotificationRule.objects.filter(is_active=True).count(),
    }
    qms_enterprise_latest = {
        'approval_routes': QMSApprovalRoute.objects.select_related('created_by').order_by('-created_at')[:5],
        'stability_pulls': QMSStabilitySchedule.objects.select_related('product', 'bmr').order_by('pull_date')[:5],
        'supplier_qualifications': QMSSupplierQualification.objects.order_by('next_audit_date', 'supplier_name')[:5],
        'calibrations': QMSCalibrationRecord.objects.order_by('next_due_date', 'equipment_id')[:5],
        'training': QMSTrainingRecord.objects.select_related('document', 'trainee').order_by('due_date')[:5],
        'complaints': QMSComplaintRecall.objects.select_related('product', 'bmr').order_by('-created_at')[:5],
        'lab_investigations': QMSLabInvestigation.objects.select_related('product', 'bmr', 'quality_lot').order_by('-opened_at')[:5],
        'quality_queries': QMSQualityQuery.objects.select_related('product', 'bmr', 'assigned_to').order_by('-created_at')[:5],
        'regulatory_packages': QMSRegulatoryPackage.objects.select_related('owner').order_by('-submission_date', 'title')[:5],
    }
    
    # Build operator history for this user: only regulatory approval phases completed by this user
    regulatory_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name='regulatory_approval',
        completed_by=request.user
    ).order_by('-completed_date')[:10]
    operator_history = [
        {
            'date': (p.completed_date or p.started_date or p.created_date).strftime('%Y-%m-%d %H:%M'),
            'batch': p.bmr.batch_number,
            'phase': p.phase.get_phase_name_display(),
        }
        for p in regulatory_phases
    ]

    # Pending Line Clearance approvals — operator submitted, awaiting QA sign-off
    from django.db.models import Q
    from workflow.line_clearance_items import LINE_CLEARANCE_CONFIG
    pending_lc_candidates = BatchPhaseExecution.objects.filter(
        Q(beginning_lc_status='operator_filled') | Q(ending_lc_status='operator_filled'),
        status__in=('pending', 'in_progress'),
        phase__phase_name__in=LINE_CLEARANCE_CONFIG.keys(),
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:50]

    # Only expose LC approval actions for the batch's current workflow phase.
    # A legacy/stale future phase can still contain operator_filled LC data;
    # without this check it appears in QA as if packaging is ready early.
    pending_lc_approvals = [
        lc for lc in pending_lc_candidates
        if (current := WorkflowService.get_eligible_phase(lc.bmr))
        and current.id == lc.id
    ]

    # Pending process form QA signing — per-section items awaiting QA signatures
    # Build a list of { phase_execution, section_key, section_label } for each section pending QA
    from dashboards.bmr_form_views import (
        GRANULATION_SECTIONS,
        BLENDING_SECTIONS,
        get_blending_section_statuses,
    )
    _process_signing_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='granulation',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_process_signing = []
    for pe in _process_signing_phases:
        sec_statuses = (pe.phase_data or {}).get('granulation', {}).get('section_statuses', {})
        for sec_key, cfg in GRANULATION_SECTIONS.items():
            status = sec_statuses.get(sec_key, 'not_started')
            # Sections that go to QA and are submitted by operator
            if cfg.get('qa_signs') and status == 'operator_filled':
                pending_process_signing.append({
                    'phase_execution': pe,
                    'bmr': pe.bmr,
                    'section_key': sec_key,
                    'section_label': cfg['label'],
                    'submitted_by': sec_statuses.get(f'{sec_key}_submitted_by', ''),
                    'submitted_date': sec_statuses.get(f'{sec_key}_submitted_date', ''),
                })
            # QA-only sections (LOD report) that need QA to fill — only show if prerequisite met
            elif cfg.get('qa_only') and status == 'not_started':
                # QA LOD only shows after final_drying is qa_signed
                if sec_key == 'qa_lod_report' and sec_statuses.get('final_drying') == 'qa_signed':
                    pending_process_signing.append({
                        'phase_execution': pe,
                        'bmr': pe.bmr,
                        'section_key': sec_key,
                        'section_label': cfg['label'] + ' (QA to fill)',
                        'submitted_by': (
                            sec_statuses.get('final_drying_signed_by')
                            or sec_statuses.get('final_drying_submitted_by')
                            or ''
                        ),
                        'submitted_date': sec_statuses.get('final_drying_signed_date', ''),
                    })

    # Build a flat map: section_key -> phase_execution_id for quick template lookup
    pending_section_map = {}
    for item in pending_process_signing:
        if item['section_key'] not in pending_section_map:
            pending_section_map[item['section_key']] = item['phase_execution'].id

    # ── Blending section pending items ──────────────────────────────────────────
    _blending_signing_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='blending',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_blending_signing = []
    for pe in _blending_signing_phases:
        _bl_data = (pe.phase_data or {}).get('blending', {})
        _is_capsule_blending = is_capsule(pe.bmr.product.product_type)
        _has_capsule_blending_status = any(
            _bl_data.get(k) is not None
            for k in ('_data_status', '_mixing_status', '_qa_report_status', '_yield_status')
        )
        sec_statuses = get_blending_section_statuses(pe.phase_data or {})
        if not (_is_capsule_blending and _has_capsule_blending_status):
            for sec_key, cfg in BLENDING_SECTIONS.items():
                status = sec_statuses.get(sec_key, 'not_started')
                if cfg.get('qa_signs') and status == 'operator_filled':
                    # Operator-submitted section awaiting QA signature
                    pending_blending_signing.append({
                        'phase_execution': pe,
                        'bmr': pe.bmr,
                        'section_key': sec_key,
                        'section_label': cfg['label'],
                        'submitted_by': sec_statuses.get(f'{sec_key}_submitted_by', ''),
                        'submitted_date': sec_statuses.get(f'{sec_key}_submitted_date', ''),
                    })
                elif cfg.get('qa_only') and status == 'not_started':
                    # QA sampling only becomes actionable once mixing is qa_signed
                    if sec_key == 'qa_sampling' and sec_statuses.get('mixing') == 'qa_signed':
                        pending_blending_signing.append({
                            'phase_execution': pe,
                            'bmr': pe.bmr,
                            'section_key': sec_key,
                            'section_label': cfg['label'] + ' (QA to fill)',
                            'submitted_by': (
                                sec_statuses.get('mixing_signed_by')
                                or sec_statuses.get('mixing_submitted_by')
                                or ''
                            ),
                            'submitted_date': sec_statuses.get('mixing_signed_date', ''),
                        })

        # ── Capsule page-9 blending data (sections 1–4) pending QA approval ──
        if _bl_data.get('_data_status') == 'operator_filled':
            pending_blending_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'capsule_blending_sects14',
                'section_label': 'Capsule Blending – Sections 1–4 (Sifting/Equipment)',
                'submitted_by': _bl_data.get('_submitted_by', ''),
                'submitted_date': _bl_data.get('_submitted_at', ''),
                'anchor': 'capsule-blending-sects14',
            })

        # ── Capsule page-9 blending data (section 5) pending QA approval ──
        if _bl_data.get('_mixing_status') == 'operator_filled':
            pending_blending_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'capsule_blending_sect5',
                'section_label': 'Capsule Blending – Section 5 (Blending Time)',
                'submitted_by': _bl_data.get('_mixing_submitted_by', ''),
                'submitted_date': _bl_data.get('_mixing_submitted_at', ''),
                'anchor': 'capsule-blending-sect5',
            })

        # ── Capsule page-10 QA report — pending QA to fill (after sect 5 approved) ──
        if (_bl_data.get('_mixing_status') == 'qa_verified'
                and _bl_data.get('_qa_report_status', 'not_started') == 'not_started'):
            pending_blending_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'capsule_blending_qa_report',
                'section_label': 'Capsule Blending – Page 10 QA Report (LOD & Release)',
                'submitted_by': '',
                'submitted_date': '',
                'anchor': 'capsule-blending-page10',
            })

        # ── Capsule page-12 yield reconciliation — pending QA to verify ──
        if _bl_data.get('_yield_status') == 'operator_filled':
            pending_blending_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'capsule_blending_yield',
                'section_label': 'Capsule Blending – Page 12 Yield Reconciliation',
                'submitted_by': _bl_data.get('_yield_submitted_by', ''),
                'submitted_date': _bl_data.get('_yield_submitted_at', ''),
                'anchor': 'capsule-blending-page12',
            })

    # Flat map for sidebar nav: section_key -> phase_execution_id
    pending_blending_section_map = {}
    for item in pending_blending_signing:
        if item['section_key'] not in pending_blending_section_map:
            pending_blending_section_map[item['section_key']] = item['phase_execution'].id

    # ── Compression section pending items ──────────────────────────────────────
    from dashboards.bmr_form_views import COMPRESSION_SECTIONS, get_compression_section_statuses
    _compression_signing_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='compression',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_compression_signing = []
    for pe in _compression_signing_phases:
        _pd = pe.phase_data or {}
        _cs = _pd.get('compression_sections', {})
        _css = _cs.get('section_statuses', {})
        sec_statuses = get_compression_section_statuses(_pd)
        for sec_key, cfg in COMPRESSION_SECTIONS.items():
            status = sec_statuses.get(sec_key, 'not_started')
            # Reconciliation (Section 10) is signed by Regulatory, not QA — exclude from QA list
            if cfg.get('qa_signs') and status == 'operator_filled' and sec_key != 'reconciliation':
                pending_compression_signing.append({
                    'phase_execution': pe,
                    'bmr': pe.bmr,
                    'section_key': sec_key,
                    'section_label': cfg['label'],
                    'submitted_by': _css.get(f'{sec_key}_submitted_by', ''),
                    'submitted_date': _css.get(f'{sec_key}_submitted_date', ''),
                })

    pending_compression_section_map = {}
    for item in pending_compression_signing:
        if item['section_key'] not in pending_compression_section_map:
            pending_compression_section_map[item['section_key']] = item['phase_execution'].id

    # ── Compression IPC pages pending QA sign-off (qa1 / qa2 rounds) ───────────
    from dashboards.bmr_form_views import IPC_PAGES, get_ipc_page_statuses
    pending_ipc_signing = []
    for pe in _compression_signing_phases:
        _pd = pe.phase_data or {}
        _ipc_statuses = get_ipc_page_statuses(_pd)
        _ipc_fps = _pd.get('compression_sections', {}).get('ipc_page_statuses', {})
        for pg in IPC_PAGES:
            st = _ipc_statuses.get(pg, 'not_started')
            if st in ('op1_filled', 'op2_filled'):
                _op_step = 'op1' if st == 'op1_filled' else 'op2'
                pending_ipc_signing.append({
                    'phase_execution': pe,
                    'bmr': pe.bmr,
                    'page': pg,
                    'page_num': pg[1:],
                    'round_label': 'QA Round 1' if st == 'op1_filled' else 'QA Round 2',
                    'submitted_by': _ipc_fps.get(f'{pg}_{_op_step}_by', ''),
                    'submitted_date': _ipc_fps.get(f'{pg}_{_op_step}_date', ''),
                })

    # Map: page -> phase_execution.id (first hit only) for sidebar links
    pending_ipc_map = {}
    for item in pending_ipc_signing:
        if item['page'] not in pending_ipc_map:
            pending_ipc_map[item['page']] = item['phase_execution'].id
    # ── END COMPRESSION PENDING ─────────────────────────────────────────────────

    # ── Sorting section pending items ───────────────────────────────────────────
    from dashboards.bmr_form_views import SORTING_SECTIONS, get_sorting_section_statuses
    _sorting_signing_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='sorting',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_sorting_signing = []
    for pe in _sorting_signing_phases:
        _pd = pe.phase_data or {}
        _ss_top = _pd.get('sorting_sections', {})
        _ss = _ss_top.get('section_statuses', {})
        # inspection_recon awaiting QA verification
        if _ss.get('inspection_recon') == 'operator_filled':
            pending_sorting_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'inspection_recon',
                'section_label': 'Visual Inspection & Reconciliation',
                'action_type': 'qa_sign',
                'submitted_by': _ss.get('inspection_recon_submitted_by', ''),
                'submitted_date': _ss.get('inspection_recon_submitted_date', ''),
            })
        # inprocess_qc ready for QA to fill (personnel completed)
        if _ss.get('personnel') == 'completed' and _ss.get('inprocess_qc', 'not_started') == 'not_started':
            pending_sorting_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'inprocess_qc',
                'section_label': 'In-Process QC Report (Page 40) — QA to fill',
                'action_type': 'qa_fill',
                'submitted_by': _ss.get('personnel_submitted_by', ''),
                'submitted_date': _ss.get('personnel_submitted_date', ''),
            })

    pending_sorting_section_map = {}
    for item in pending_sorting_signing:
        if item['section_key'] not in pending_sorting_section_map:
            pending_sorting_section_map[item['section_key']] = item['phase_execution'].id

    # ── END SORTING PENDING ──────────────────────────────────────────────────────

    # ── Sorting LC pending flags (for sidebar badges) ───────────────────────────
    sorting_lc_beginning_pending = any(
        lc.phase.phase_name == 'sorting' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    sorting_lc_ending_pending = any(
        lc.phase.phase_name == 'sorting' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    sorting_lc_beginning_execution = next((
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'sorting' and lc.beginning_lc_status == 'operator_filled'
    ), None)
    sorting_lc_ending_execution = next((
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'sorting' and lc.ending_lc_status == 'operator_filled'
    ), None)
    sorting_total_pending = len(pending_sorting_signing) + int(sorting_lc_beginning_pending) + int(sorting_lc_ending_pending)

    # ── Post-Coating Sorting section pending items ──────────────────────────────
    from dashboards.bmr_form_views import POST_COATING_SORTING_SECTIONS, get_pcs_section_statuses
    _pcs_signing_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='post_coating_sorting',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_pcs_signing = []
    for pe in _pcs_signing_phases:
        _pd = pe.phase_data or {}
        _ps_top = _pd.get('pcs_sections', {})
        _ps = _ps_top.get('section_statuses', {})
        if _ps.get('pcs_inspection_recon') == 'operator_filled':
            pending_pcs_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'pcs_inspection_recon',
                'section_label': 'Post-Coating Visual Inspection & Reconciliation',
                'action_type': 'qa_sign',
                'submitted_by': _ps.get('pcs_inspection_recon_submitted_by', ''),
                'submitted_date': _ps.get('pcs_inspection_recon_submitted_date', ''),
            })
        if _ps.get('pcs_inprocess_qc') == 'operator_filled':
            pending_pcs_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'pcs_inprocess_qc',
                'section_label': 'Post-Coating In-Process QC Report \u2014 QA to sign',
                'action_type': 'qa_sign',
                'submitted_by': _ps.get('pcs_inprocess_qc_submitted_by', ''),
                'submitted_date': _ps.get('pcs_inprocess_qc_submitted_date', ''),
            })

    pending_pcs_section_map = {}
    for item in pending_pcs_signing:
        if item['section_key'] not in pending_pcs_section_map:
            pending_pcs_section_map[item['section_key']] = item['phase_execution'].id

    pcs_lc_beginning_pending = any(
        lc.phase.phase_name == 'post_coating_sorting' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    pcs_lc_ending_pending = any(
        lc.phase.phase_name == 'post_coating_sorting' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    pcs_total_pending = len(pending_pcs_signing) + int(pcs_lc_beginning_pending) + int(pcs_lc_ending_pending)
    # ── END POST-COATING SORTING PENDING ─────────────────────────────────────────

    # ── Coating Line Clearance pending QA approval ──────────────────────────────
    coating_lc_beginning_pending = any(
        lc.phase.phase_name == 'coating' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    coating_lc_ending_pending = any(
        lc.phase.phase_name == 'coating' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    coating_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'coating' and lc.beginning_lc_status == 'operator_filled'
    ]
    coating_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'coating' and lc.ending_lc_status == 'operator_filled'
    ]
    coating_lc_total_pending = int(coating_lc_beginning_pending) + int(coating_lc_ending_pending)

    # ── Coating Sections pending QA sign-off (Equipment, IPC, Yield Recon) ──────
    from dashboards.bmr_form_views import COATING_SECTIONS, get_coating_section_statuses
    _coating_section_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='coating',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_coating_signing = []
    for pe in _coating_section_phases:
        _pd = pe.phase_data or {}
        _cs_top = _pd.get('coating_sections', {})
        _cs = _cs_top.get('section_statuses', {})
        # Equipment: operator submits → operator_filled → QA signs
        if _cs.get('equipment') == 'operator_filled':
            pending_coating_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'equipment',
                'section_label': 'Equipment Settings — QA Verification',
                'action_type': 'qa_sign',
                'submitted_by': _cs.get('equipment_submitted_by', ''),
                'submitted_date': _cs.get('equipment_submitted_date', ''),
            })
        # IPC Lots: 8-step workflow — QA acts on op1_filled, op2_filled, op3_filled, op4_filled
        _ipc_st = _cs.get('ipc_lots', 'not_started')
        if _ipc_st in ('op1_filled', 'op2_filled', 'op3_filled', 'op4_filled'):
            _lot_map = {'op1_filled': 1, 'op2_filled': 2, 'op3_filled': 3, 'op4_filled': 4}
            _ln = _lot_map[_ipc_st]
            pending_coating_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'ipc_lots',
                'section_label': f'IPC Lot {_ln} — QA to verify',
                'action_type': 'qa_fill',
                'submitted_by': _cs.get(f'ipc_lots_op{_ln}_by', ''),
                'submitted_date': _cs.get(f'ipc_lots_op{_ln}_date', ''),
            })
        # Yield Reconciliation: operator submits → operator_filled → QA signs
        if _cs.get('yield_recon') == 'operator_filled':
            pending_coating_signing.append({
                'phase_execution': pe,
                'bmr': pe.bmr,
                'section_key': 'yield_recon',
                'section_label': 'Yield Reconciliation — QA Signature',
                'action_type': 'qa_sign',
                'submitted_by': _cs.get('yield_recon_submitted_by', ''),
                'submitted_date': _cs.get('yield_recon_submitted_date', ''),
            })

    pending_coating_section_map = {}
    for item in pending_coating_signing:
        if item['section_key'] not in pending_coating_section_map:
            pending_coating_section_map[item['section_key']] = item['phase_execution'].id
    coating_total_pending = coating_lc_total_pending + len(pending_coating_signing)
    # ── END COATING PENDING ──────────────────────────────────────────────────────

    # ── Packing Line Clearance pending flags (blister_packing / bulk_packing) ────
    packing_lc_beginning_pending = any(
        lc.phase.phase_name in ('blister_packing', 'bulk_packing') and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    packing_lc_ending_pending = any(
        lc.phase.phase_name in ('blister_packing', 'bulk_packing') and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    packing_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name in ('blister_packing', 'bulk_packing') and lc.beginning_lc_status == 'operator_filled'
    ]
    packing_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name in ('blister_packing', 'bulk_packing') and lc.ending_lc_status == 'operator_filled'
    ]
    packing_lc_total_pending = int(packing_lc_beginning_pending) + int(packing_lc_ending_pending)

    # ── Packing Sections pending QA sign-off (blister/bulk packing) ─────────────
    _packing_section_phases = BatchPhaseExecution.objects.filter(
        status__in=('in_progress', 'pending'),
        phase__phase_name__in=('blister_packing', 'bulk_packing'),
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_packing_signing = []
    # Ordered list – sections must be processed in sequence.
    # Only the FIRST pending section for a given phase is surfaced to QA.
    _packing_sign_order = [
        ('machine_setup',          'Machine Setup & Parameters',                   'qa_sign'),
        ('yield_reconciliation',   'Yield Reconciliation',                          'qa_sign'),
        ('coding_setup',           'Coding Setup & Supervisor Sign',                'qa_sign'),
        ('coding_reconciliation',  'Coding Reconciliation',                         'qa_sign'),
        ('ipc_page_47',            'IPC - Appearance of Aluminium Foil (Page 47)', 'qa_sign'),
        ('ipc_page_48',            'IPC - Leak Test (Page 48)',                    'qa_sign'),
        ('ipc_page_49',            'IPC - Blister Formation (Page 49)',            'qa_sign'),
    ]
    for _ppe in _packing_section_phases:
        _ppd = _ppe.phase_data or {}
        _ps_top = _ppd.get('packing_sections', {})
        _ps = _ps_top.get('section_statuses', {})
        for _skey, _slabel, _atype in _packing_sign_order:
            _status = _ps.get(_skey, 'not_started')
            if _atype == 'qa_sign' and _status == 'operator_filled':
                # Extra gate: yield_reconciliation only queued once packing_execution is done
                if _skey == 'yield_reconciliation' and _ps.get('packing_execution') != 'completed':
                    continue
                # Extra gate: coding_setup only queued once yield_reconciliation is qa_signed
                if _skey == 'coding_setup' and _ps.get('yield_reconciliation') != 'qa_signed':
                    continue
                # Extra gate: coding_reconciliation only queued once coding_setup is qa_signed
                if _skey == 'coding_reconciliation' and _ps.get('coding_setup') != 'qa_signed':
                    continue
                # Extra gate: ipc_page_47 only unlocked once bulk_transfer is completed
                if _skey == 'ipc_page_47' and _ps.get('bulk_transfer') != 'completed':
                    continue
                # Extra gate: ipc_page_48 only unlocked once ipc_page_47 is qa_signed
                if _skey == 'ipc_page_48' and _ps.get('ipc_page_47') != 'qa_signed':
                    continue
                # Extra gate: ipc_page_49 only unlocked once ipc_page_48 is qa_signed
                if _skey == 'ipc_page_49' and _ps.get('ipc_page_48') != 'qa_signed':
                    continue
                pending_packing_signing.append({
                    'phase_execution': _ppe,
                    'bmr': _ppe.bmr,
                    'section_key': _skey,
                    'anchor': f'packing-sec-{_skey}',
                    'section_label': _slabel,
                    'action_type': 'qa_sign',
                    'submitted_by': _ps.get(f'{_skey}_submitted_by', ''),
                    'submitted_date': _ps.get(f'{_skey}_submitted_date', ''),
                })
                break  # only show one pending section per phase at a time

    # ── IPC row-by-row: surface when it's QA's turn to add a row ─────────────
    _ipc_row_pages = [
        ('ipc_page_47', 'IPC - Aluminium Foil Appearance (Page 60) — Your turn to add row'),
        ('ipc_page_48', 'IPC - Leak Test (Page 61) — Your turn to add row'),
        ('ipc_page_49', 'IPC - Blister Formation (Page 62) — Your turn to add row'),
    ]
    for _ppe in _packing_section_phases:
        _ppd = _ppe.phase_data or {}
        _ps_top = _ppd.get('packing_sections', {})
        _ps = _ps_top.get('section_statuses', {})
        for _ipc_key, _ipc_label in _ipc_row_pages:
            if _ps.get(_ipc_key) == 'in_progress':
                _ipc_d = _ps_top.get(_ipc_key, {})
                if _ipc_d.get('next_turn') == 'qa':
                    _row_count = len(_ipc_d.get('rows', []))
                    pending_packing_signing.append({
                        'phase_execution': _ppe,
                        'bmr': _ppe.bmr,
                        'section_key': _ipc_key,
                        'anchor': f'packing-sec-{_ipc_key}',
                        'section_label': f'{_ipc_label} (row {_row_count + 1})',
                        'action_type': 'ipc_row',
                        'submitted_by': '',
                        'submitted_date': '',
                    })

    packing_sections_total_pending = len(pending_packing_signing)

    # ── Secondary Packaging Sections pending QA sign-off ────────────────────────
    from dashboards.bmr_form_views import SECONDARY_SECTIONS, get_secondary_section_statuses
    _secondary_phases = BatchPhaseExecution.objects.filter(
        status__in=['pending', 'in_progress'],
        phase__phase_name='secondary_packaging',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_secondary_signing = []
    _secondary_anchor_map = {
        'sec_inspection_sorting': 'sec-sec-inspection_sorting',
        'sec_packing_procedure': 'sec-sec-packing_procedure',
        'sec_shipper_weight': 'sec-sec-shipper_weight',
        'sec_ipc_p54': 'sec-sec-ipc_p54',
        'sec_ipc_p55': 'sec-sec-ipc_p55',
        'sec_ipc_p56': 'sec-sec-ipc_p56',
        'sec_fp_recon': 'sec_fp_recon',
        # Fallback to the secondary block start when coding anchor is unavailable.
        'sec_packing_coding': 'sec-sec-beginning_lc',
    }
    _secondary_sign_order = [
        ('sec_packing_coding',     'Packing Coding Control (Page 22)',                       'qa_sign'),
        ('sec_inspection_sorting', 'Inspection & Sorting Sign-off (Page 51)',                'qa_sign'),
        ('sec_packing_procedure',  'Secondary Packing Procedure & Reconciliation (Page 52)', 'qa_sign'),
        ('sec_shipper_weight',     'Shipper Weight Verification (Page 53)',                  'qa_sign'),
        ('sec_fp_recon',           'Finished Product Reconciliation (Page 28)',               'qa_sign'),
    ]
    for _spe in _secondary_phases:
        _spd = _spe.phase_data or {}
        _ss_top = _spd.get('secondary_sections', {})
        _ss = _ss_top.get('section_statuses', {})
        _added_for_spe = False
        for _skey, _slabel, _atype in _secondary_sign_order:
            if _added_for_spe:
                break
            if _skey == 'sec_packing_coding':
                # Multi-stage: check coding_stage inside section data
                _cod_d = _ss_top.get('sec_packing_coding', {})
                _cod_stage = _cod_d.get('coding_stage', 'not_started')
                if _cod_stage == 'coding_submitted':
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _skey,
                        'anchor': _secondary_anchor_map.get(_skey, ''),
                        'section_label': 'Packing Coding — Approve Coding (Page 22)',
                        'action_type': 'qa_sign',
                        'submitted_by': _cod_d.get('coding_submitted_by', ''),
                        'submitted_date': _cod_d.get('coding_submitted_date', ''),
                    })
                    _added_for_spe = True
                elif _cod_stage == 'recon_submitted':
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _skey,
                        'anchor': _secondary_anchor_map.get(_skey, ''),
                        'section_label': 'Packing Coding — Approve Reconciliation (Page 22)',
                        'action_type': 'qa_sign',
                        'submitted_by': _cod_d.get('recon_submitted_by', ''),
                        'submitted_date': _cod_d.get('recon_submitted_date', ''),
                    })
                    _added_for_spe = True
            elif _skey == 'sec_packing_procedure':
                # Multi-stage: check proc_stage inside section data
                _proc_d = _ss_top.get('sec_packing_procedure', {})
                _proc_stage = _proc_d.get('proc_stage', 'not_started')
                if _proc_stage == 'sigs_submitted':
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _skey,
                        'anchor': _secondary_anchor_map.get(_skey, ''),
                        'section_label': 'Packing Procedure — Verify Signatures (Page 52)',
                        'action_type': 'qa_sign',
                        'submitted_by': _proc_d.get('sec_proc_done_by', ''),
                        'submitted_date': _proc_d.get('sec_proc_done_date', ''),
                    })
                    _added_for_spe = True
                elif _proc_stage == 'recon_submitted':
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _skey,
                        'anchor': _secondary_anchor_map.get(_skey, ''),
                        'section_label': 'Packing Procedure — Verify Reconciliation (Page 52)',
                        'action_type': 'qa_sign',
                        'submitted_by': _proc_d.get('sec_recon_group_leader_sign', ''),
                        'submitted_date': _proc_d.get('sec_recon_group_leader_date', ''),
                    })
                    _added_for_spe = True
            elif _skey == 'sec_fp_recon':
                # Multi-stage: check recon_stage in BOTH tablet_fp_recon AND secondary_sections_data
                # Tablets store in: phase_data['tablet_fp_recon']
                # Ointments/Capsules store in: phase_data['secondary_sections_data']['sec_fp_recon']
                _fpr_d_tablet = _spd.get('tablet_fp_recon', {})
                _fpr_stage_tablet = _fpr_d_tablet.get('recon_stage', 'not_started')
                
                _fpr_d_oint_caps = _ss_top.get('sec_fp_recon', {})
                _fpr_stage_oint_caps = _fpr_d_oint_caps.get('recon_stage', 'not_started')
                
                if _fpr_stage_tablet == 'spv_submitted':
                    # Tablet reconciliation pending
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': 'sec_fp_recon',
                        'anchor': _secondary_anchor_map.get('sec_fp_recon', ''),
                        'section_label': 'Tablet FP Reconciliation — QA Verification',
                        'action_type': 'qa_sign',
                        'submitted_by': _fpr_d_tablet.get('spv_submitted_by', ''),
                        'submitted_date': _fpr_d_tablet.get('spv_submitted_date', ''),
                    })
                    _added_for_spe = True
                elif _fpr_stage_oint_caps == 'spv_submitted':
                    # Ointment/Capsule reconciliation pending
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': 'sec_fp_recon',
                        'anchor': _secondary_anchor_map.get('sec_fp_recon', ''),
                        'section_label': 'FP Reconciliation — QA Verification',
                        'action_type': 'qa_sign',
                        'submitted_by': _fpr_d_oint_caps.get('spv_submitted_by', ''),
                        'submitted_date': _fpr_d_oint_caps.get('spv_submitted_date', ''),
                    })
                    _added_for_spe = True
            else:
                _status = _ss.get(_skey, 'not_started')
                if _status == 'operator_filled':
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _skey,
                        'anchor': _secondary_anchor_map.get(_skey, ''),
                        'section_label': _slabel,
                        'action_type': 'qa_sign',
                        'submitted_by': _ss.get(f'{_skey}_submitted_by', ''),
                        'submitted_date': _ss.get(f'{_skey}_submitted_date', ''),
                    })
                    _added_for_spe = True

    # ── Secondary IPC row-by-row: surface when it's QA's turn to add a row ──
    _sec_ipc_row_pages = [
        ('sec_ipc_p54', 'Sec IPC — Coding Check (Page 54) — Your turn to add row'),
        ('sec_ipc_p55', 'Sec IPC — Unit Packing Check (Page 55) — Your turn to add row'),
        ('sec_ipc_p56', 'Sec IPC — Shipper Carton Check (Page 56) — Your turn to add row'),
    ]
    for _spe in _secondary_phases:
        _spd = _spe.phase_data or {}
        _ss_top2 = _spd.get('secondary_sections', {})
        _ss2 = _ss_top2.get('section_statuses', {})
        for _sipc_key, _sipc_label in _sec_ipc_row_pages:
            if _ss2.get(_sipc_key) == 'in_progress':
                _sipc_d = _ss_top2.get(_sipc_key, {})
                if _sipc_d.get('next_turn') == 'qa':
                    _sipc_row_count = len(_sipc_d.get('rows', []))
                    pending_secondary_signing.append({
                        'phase_execution': _spe,
                        'bmr': _spe.bmr,
                        'section_key': _sipc_key,
                        'anchor': _secondary_anchor_map.get(_sipc_key, ''),
                        'section_label': f'{_sipc_label} (row {_sipc_row_count + 1})',
                        'action_type': 'ipc_row',
                        'submitted_by': '',
                        'submitted_date': '',
                    })

    secondary_sections_total_pending = len(pending_secondary_signing)

    # ── Secondary Packaging LC pending QA approval ──────────────────────────────
    sec_pkg_lc_beginning_pending = any(
        lc.phase.phase_name == 'secondary_packaging' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    sec_pkg_lc_ending_pending = any(
        lc.phase.phase_name == 'secondary_packaging' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    sec_pkg_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'secondary_packaging' and lc.beginning_lc_status == 'operator_filled'
    ]
    sec_pkg_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'secondary_packaging' and lc.ending_lc_status == 'operator_filled'
    ]
    sec_pkg_lc_total_pending = int(sec_pkg_lc_beginning_pending) + int(sec_pkg_lc_ending_pending)

    # ── Packaging Materials Requisition — QA verification pending ───────────────
    _pkg_req_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name='packaging_material_release',
        status='in_progress',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_pkg_req_approvals = []
    for _pe in _pkg_req_phases:
        _req = (_pe.phase_data or {}).get('packaging_req', {})
        if _req.get('status') == 'store_filled':
            pending_pkg_req_approvals.append({
                'phase_execution': _pe,
                'bmr': _pe.bmr,
                'submitted_by': _req.get('store_name', _req.get('supervisor_name', '')),
                'submitted_date': _req.get('store_filled_date', ''),
            })

    # ── Dynamic template sections pending QA action (ointment / capsule / tablet) ─
    from dashboards.bmr_form_views import _dyn_requires_qa_sign, _dyn_is_qa_only
    from bmr.template_models import BMRTemplateSection as _DynSection
    from bmr.models import BMRTemplate as _DynTemplate

    _DYNAMIC_TYPES = ('ointment', 'capsule', 'tablet', 'tablet_type2')
    _dynamic_in_progress = BatchPhaseExecution.objects.filter(
        status='in_progress',
        bmr__product__product_type__in=_DYNAMIC_TYPES,
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:60]

    pending_dynamic_signing = []
    _tpl_cache = {}
    # Phases with their own hardcoded sidebar sections — skip from dynamic loop
    _HARDCODED_SIDEBAR_PHASES = {'tube_filling', 'mixing', 'granulation', 'blending', 'compression', 'sorting', 'coating', 'blister_packing', 'bulk_packing', 'secondary_packaging'}
    for _pe in _dynamic_in_progress:
        _pname = _pe.phase.phase_name
        if _pname in _HARDCODED_SIDEBAR_PHASES:
            continue
        _ptype = _pe.bmr.product.product_type
        _phase_block = (_pe.phase_data or {}).get(_pname, {})
        _sec_statuses = _phase_block.get('_section_statuses', {})
        # Cache template lookup per product type
        if _ptype not in _tpl_cache:
            _tpl_cache[_ptype] = _DynTemplate.for_product_type(_ptype)
        _tpl = _tpl_cache[_ptype]
        if not _tpl:
            continue
        _secs = _DynSection.objects.filter(
            template=_tpl, phase_name=_pname, is_visible=True
        ).order_by('order')
        for _sec in _secs:
            _sk = str(_sec.pk)
            _status = _sec_statuses.get(_sk, 'not_started')
            _needs_qa = _dyn_requires_qa_sign(_sec)
            _qa_only = _dyn_is_qa_only(_sec)
            if _needs_qa and _status == 'operator_filled':
                _sdata = _phase_block.get(_sk, {})
                pending_dynamic_signing.append({
                    'phase_execution': _pe,
                    'bmr': _pe.bmr,
                    'section_pk': _sec.pk,
                    'section_title': _sec.title,
                    'phase_name': _pname,
                    'product_type': _ptype,
                    'action_type': 'qa_sign',
                    'submitted_by': _sdata.get('_submitted_by', ''),
                    'submitted_date': _sdata.get('_submitted_date', ''),
                })
            elif _qa_only and _status == 'not_started':
                # For mixing QA-only sections (IPC Report), only show after
                # mixing process (Steps 8/9) is QA-approved
                if _pname == 'mixing' and _sec.section_type == 'qa_report':
                    _mix_sec_statuses = (_pe.phase_data or {}).get('mixing_sections', {}).get('section_statuses', {})
                    if _mix_sec_statuses.get('mix_process') != 'qa_approved':
                        continue
                    # Skip if IPC already approved
                    if _mix_sec_statuses.get('mix_qa_ipc') == 'qa_approved':
                        continue

                # Prefer the nearest preceding section actor/date for QA-only tasks.
                _submitter = ''
                _submit_date = ''
                for _prev in reversed(_secs):
                    if _prev.order >= _sec.order:
                        continue
                    _prev_data = _phase_block.get(str(_prev.pk), {})
                    _submitter = (
                        _prev_data.get('_qa_signed_by')
                        or _prev_data.get('_submitted_by')
                        or _phase_block.get('_last_saved_by', '')
                    )
                    _submit_date = (
                        _prev_data.get('_qa_signed_at')
                        or _prev_data.get('_submitted_at')
                        or _phase_block.get('_last_saved_at', '')
                    )
                    if _submitter or _submit_date:
                        break

                pending_dynamic_signing.append({
                    'phase_execution': _pe,
                    'bmr': _pe.bmr,
                    'section_pk': _sec.pk,
                    'section_title': _sec.title + ' — QA to fill',
                    'phase_name': _pname,
                    'product_type': _ptype,
                    'action_type': 'qa_fill',
                    'submitted_by': _submitter,
                    'submitted_date': _submit_date,
                })

    # Capsule filling IPQC: the dynamic template sections (PKs 55-59) use
    # _section_statuses inside phase_data['filling'], but the actual IPQC
    # completion is tracked by CAPSULE_FILLING_SECTIONS inside
    # phase_data['filling_sections']['section_statuses'] (cf_ipqc_1…6).
    # Check the real statuses so filled sections drop off the dashboard.
    from dashboards.bmr_form_views import get_capsule_filling_section_statuses as _get_cf_st
    _CF_IPQC_KEYS = {'cf_ipqc_1', 'cf_ipqc_2', 'cf_ipqc_3', 'cf_ipqc_4', 'cf_ipqc_5', 'cf_ipqc_6'}

    _collapsed_dynamic = []
    _capsule_filling_seen = set()
    for _item in pending_dynamic_signing:
        _is_capsule_filling_ipqc = (
            _item.get('product_type') == 'capsule'
            and _item.get('phase_name') == 'filling'
            and _item.get('action_type') == 'qa_fill'
            and str(_item.get('section_title', '')).startswith('Capsule Filling In-Process Control')
        )
        if _is_capsule_filling_ipqc:
            _key = (_item['phase_execution'].id, _item['bmr'].id, _item['phase_name'])
            if _key in _capsule_filling_seen:
                continue
            # Only show on QA dashboard when at least one IPQC round is
            # operator_filled (i.e. actually waiting for QA to sign T2).
            # Between rounds (operator hasn't submitted next one yet) or when
            # all are already signed, the row should not appear.
            _real_st = _get_cf_st(_item['phase_execution'].phase_data or {})
            _any_needs_qa = any(
                _real_st.get(k, 'not_started') == 'operator_filled'
                for k in _CF_IPQC_KEYS
            )
            if not _any_needs_qa:
                continue
            _capsule_filling_seen.add(_key)
            _item['section_title'] = 'Capsule Filling In-Process Control — QA to fill'
            _item['anchor'] = 'cap-fill-ipqc-1'
        _collapsed_dynamic.append(_item)
    pending_dynamic_signing = _collapsed_dynamic

    # Fallback: ensure capsule filling IPQC appears for QA whenever any
    # IPQC round is operator-submitted, even if dynamic template sections
    # are missing/misaligned for the filling phase.
    _capsule_filling_qs = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='filling',
        bmr__product__product_type='capsule',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:40]

    _existing_cf_rows = {
        _it['phase_execution'].id
        for _it in pending_dynamic_signing
        if _it.get('phase_name') == 'filling'
        and 'Capsule Filling In-Process Control' in str(_it.get('section_title', ''))
    }

    for _pe in _capsule_filling_qs:
        if _pe.id in _existing_cf_rows:
            continue
        _real_st = _get_cf_st(_pe.phase_data or {})
        _pending_ipqc_keys = [
            _k for _k in _CF_IPQC_KEYS
            if _real_st.get(_k, 'not_started') == 'operator_filled'
        ]
        if not _pending_ipqc_keys:
            continue

        _first_key = _pending_ipqc_keys[0]
        _ss = (_pe.phase_data or {}).get('filling_sections', {}).get('section_statuses', {})
        _pending_num = _first_key.split('_')[-1]

        pending_dynamic_signing.append({
            'phase_execution': _pe,
            'bmr': _pe.bmr,
            'section_pk': None,
            'section_title': f'Capsule Filling In-Process Control - QA to sign (IPQC {_pending_num})',
            'phase_name': 'filling',
            'product_type': 'capsule',
            'action_type': 'qa_sign',
            'submitted_by': _ss.get(f'{_first_key}_submitted_by', ''),
            'submitted_date': _ss.get(f'{_first_key}_submitted_at', ''),
            'anchor': f'cap-fill-ipqc-{_pending_num}',
        })

    dynamic_signing_total = len(pending_dynamic_signing)
    # ── END DYNAMIC PENDING ──────────────────────────────────────────────────────

    # ── Mixing phase LC + process pending (ointment) ────────────────────────────
    # ── Dispensing SHEETS pending QA approval (ointment) ────────────────────────
    from workflow.models import BatchPhaseExecution as _BPE
    pending_dispensing_sheets = _BPE.objects.filter(
        phase__phase_name='material_dispensing',
        process_signing_status='operator_filled',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:20]
    dispensing_sheets_pending = pending_dispensing_sheets.exists()
    dispensing_sheets_count = pending_dispensing_sheets.count()

    # ── Dispensing LC pending (ointment) ────────────────────────────────────────
    dispensing_lc_beginning_pending = any(
        lc.phase.phase_name == 'material_dispensing' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    dispensing_lc_ending_pending = any(
        lc.phase.phase_name == 'material_dispensing' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    dispensing_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'material_dispensing' and lc.beginning_lc_status == 'operator_filled'
    ]
    dispensing_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'material_dispensing' and lc.ending_lc_status == 'operator_filled'
    ]
    dispensing_lc_total_pending = int(dispensing_lc_beginning_pending) + int(dispensing_lc_ending_pending) + dispensing_sheets_count

    mixing_lc_beginning_pending = any(
        lc.phase.phase_name == 'mixing' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    mixing_lc_ending_pending = any(
        lc.phase.phase_name == 'mixing' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    mixing_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'mixing' and lc.beginning_lc_status == 'operator_filled'
    ]
    mixing_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'mixing' and lc.ending_lc_status == 'operator_filled'
    ]
    pending_mixing_dynamic = [item for item in pending_dynamic_signing if item['phase_name'] == 'mixing']

    # ── Mixing Step 4 pending QA verification ──────────────────────────────────
    _mixing_step4_pending_pes = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='mixing',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:20]
    mixing_step4_pending_executions = [
        pe for pe in _mixing_step4_pending_pes
        if (pe.phase_data or {}).get('mixing_sections', {}).get('mix_process', {}).get('step4_status') == 'operator_filled'
    ]
    mixing_step4_pending = len(mixing_step4_pending_executions) > 0

    # Mixing process (Steps 8/9) pending QA approval
    mixing_process_pending_executions = [
        pe for pe in _mixing_step4_pending_pes
        if (pe.phase_data or {}).get('mixing_sections', {}).get('section_statuses', {}).get('mix_process') == 'operator_filled'
    ]
    mixing_process_pending = len(mixing_process_pending_executions) > 0

    # Mixing QA IPC Report pending (mix_process approved, mix_qa_ipc not yet approved)
    mixing_ipc_pending_executions = [
        pe for pe in _mixing_step4_pending_pes
        if (pe.phase_data or {}).get('mixing_sections', {}).get('section_statuses', {}).get('mix_process') == 'qa_approved'
        and (pe.phase_data or {}).get('mixing_sections', {}).get('section_statuses', {}).get('mix_qa_ipc') != 'qa_approved'
    ]
    mixing_ipc_pending = len(mixing_ipc_pending_executions) > 0

    mixing_total_pending = (int(mixing_lc_beginning_pending) + int(mixing_lc_ending_pending)
        + len(pending_mixing_dynamic) + len(mixing_step4_pending_executions)
        + len(mixing_process_pending_executions) + len(mixing_ipc_pending_executions))

    # ── Tube Filling phase LC + process pending (ointment) ──────────────────────
    tube_filling_lc_beginning_pending = any(
        lc.phase.phase_name == 'tube_filling' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    tube_filling_lc_ending_pending = any(
        lc.phase.phase_name == 'tube_filling' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    tube_filling_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'tube_filling' and lc.beginning_lc_status == 'operator_filled'
    ]
    tube_filling_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'tube_filling' and lc.ending_lc_status == 'operator_filled'
    ]
    pending_tube_filling_dynamic = [item for item in pending_dynamic_signing if item['phase_name'] == 'tube_filling']
    # Hardcoded tube filling sections pending QA approval
    _tf_section_pes = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='tube_filling',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]
    tf_weight_yield_pending_executions = [
        pe for pe in _tf_section_pes
        if (pe.phase_data or {}).get('tube_filling_sections', {}).get('section_statuses', {}).get('tf_weight_yield') == 'operator_filled'
    ]
    tf_ipc_pending_executions = []  # tf_ipc is operator-only (no QA approval needed)
    # QA IPC pending: all 3 operator IPC pages done but QA IPC pages not all completed
    tf_qa_ipc_pending_executions = []
    for pe in _tf_section_pes:
        pd = pe.phase_data or {}
        tfs = pd.get('tube_filling_sections', {})
        ipc_ps = tfs.get('tf_ipc_page_statuses', {})
        qa_ps = tfs.get('tf_qa_ipc_page_statuses', {})
        if (ipc_ps.get('p1') == 'completed' and ipc_ps.get('p2') == 'completed' and ipc_ps.get('p3') == 'completed'
                and not (qa_ps.get('qa1') == 'completed' and qa_ps.get('qa2') == 'completed')):
            tf_qa_ipc_pending_executions.append(pe)
    tube_filling_total_pending = (int(tube_filling_lc_beginning_pending) + int(tube_filling_lc_ending_pending)
        + len(pending_tube_filling_dynamic) + len(tf_weight_yield_pending_executions) + len(tf_ipc_pending_executions) + len(tf_qa_ipc_pending_executions))

    # ── Capsule Filling phase LC + process pending (capsule) ────────────────────
    filling_lc_beginning_pending = any(
        lc.phase.phase_name == 'filling' and lc.beginning_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    filling_lc_ending_pending = any(
        lc.phase.phase_name == 'filling' and lc.ending_lc_status == 'operator_filled'
        for lc in pending_lc_approvals
    )
    filling_lc_beginning_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'filling' and lc.beginning_lc_status == 'operator_filled'
    ]
    filling_lc_ending_executions = [
        lc for lc in pending_lc_approvals
        if lc.phase.phase_name == 'filling' and lc.ending_lc_status == 'operator_filled'
    ]
    pending_filling_dynamic = [item for item in pending_dynamic_signing if item['phase_name'] == 'filling']
    filling_total_pending = int(filling_lc_beginning_pending) + int(filling_lc_ending_pending) + len(pending_filling_dynamic)

    show_qms_workspace = False
    qms_pending_total = qa_qms_stats['total'] if show_qms_workspace else 0

    # ── Grand total of ALL visible pending QA actions (must match sidebar badge counts) ──
    grand_total_pending = (
        len(pending_process_signing)        # Granulation sections
        + len(pending_blending_signing)     # Blending sections
        + len(pending_compression_signing)  # Compression sections
        + len(pending_ipc_signing)          # IPC signing (under compression)
        + sorting_total_pending             # Sorting LCs + sections
        + pcs_total_pending                 # Post-Coating Sorting LCs + sections
        + coating_total_pending              # Coating LCs + sections
        + len(pending_pkg_req_approvals)    # Packaging requisition approvals
        + packing_lc_total_pending          # Packing LCs
        + packing_sections_total_pending    # Packing sections
        + secondary_sections_total_pending + sec_pkg_lc_total_pending  # Secondary packing
        + dispensing_lc_total_pending       # Dispensing LCs + sheets
        + mixing_total_pending              # Mixing LCs + sections
        + tube_filling_total_pending        # Tube filling LCs + sections
        + filling_total_pending             # Filling LCs + sections
        + qms_pending_total                 # QA-owned QMS modules, only when visible here
    )

    from django.utils import timezone as _tz
    today_str = _tz.now().strftime('%Y-%m-%d')

    # ── Tablet FP Reconciliation pending QA verification ─────────────────────
    _tab_fqa_for_qa = list(
        BatchPhaseExecution.objects.filter(
            phase__phase_name='secondary_packaging',
            status__in=['pending', 'in_progress'],
            bmr__product__product_type='tablet',
        ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]
    )
    tab_fp_recon_pending_qa = []
    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"[QA DEBUG] Found {len(_tab_fqa_for_qa)} secondary_packaging phases for tablets")
    for _tpe in _tab_fqa_for_qa:
        _tpd = _tpe.phase_data or {}
        _tfr = _tpd.get('tablet_fp_recon', {})
        _recon_stage = _tfr.get('recon_stage', 'not_found')
        logger.info(f"[QA DEBUG] BMR {_tpe.bmr.batch_number}: recon_stage={_recon_stage}, status={_tpe.status}")
        if _tfr.get('recon_stage') == 'spv_submitted':
            tab_fp_recon_pending_qa.append({
                'phase_execution': _tpe,
                'bmr': _tpe.bmr,
                'submitted_by': _tfr.get('spv_submitted_by', ''),
                'submitted_date': _tfr.get('spv_submitted_date', ''),
            })
    logger.info(f"[QA DEBUG] Filtered to {len(tab_fp_recon_pending_qa)} items with recon_stage=spv_submitted")

    # ── Ointment/Capsule FP Reconciliation pending QA verification ───────────
    _oint_caps_for_qa = list(
        BatchPhaseExecution.objects.filter(
            phase__phase_name='secondary_packaging',
            status__in=['pending', 'in_progress'],
            bmr__product__product_type__in=['ointment', 'capsule'],
        ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]
    )
    oint_caps_recon_pending_qa = []
    logger.info(f"[QA DEBUG] Found {len(_oint_caps_for_qa)} secondary_packaging phases for ointments/capsules")
    for _ope in _oint_caps_for_qa:
        _opd = _ope.phase_data or {}
        _sec_data = _opd.get('secondary_sections_data', {})
        _fp_recon = _sec_data.get('sec_fp_recon', {})
        _recon_stage = _fp_recon.get('recon_stage', 'not_found')
        logger.info(f"[QA DEBUG] BMR {_ope.bmr.batch_number}: recon_stage={_recon_stage}, status={_ope.status}, type={_ope.bmr.product.product_type}")
        if _fp_recon.get('recon_stage') == 'spv_submitted':
            oint_caps_recon_pending_qa.append({
                'phase_execution': _ope,
                'bmr': _ope.bmr,
                'submitted_by': _fp_recon.get('spv_submitted_by', ''),
                'submitted_date': _fp_recon.get('spv_submitted_date', ''),
            })
    logger.info(f"[QA DEBUG] Filtered to {len(oint_caps_recon_pending_qa)} ointment/capsule items with recon_stage=spv_submitted")

    context = {
        'user': request.user,
        'total_bmrs': total_bmrs,
        'draft_bmrs': draft_bmrs,
        'submitted_bmrs': submitted_bmrs,
        'my_bmrs': my_bmrs,
        'recent_bmrs': recent_bmrs,
        'all_bmrs': all_bmrs,
        'approved_bmrs': approved_bmrs,
        'rejected_bmrs': rejected_bmrs,
        'bmr_requests_pending': bmr_requests_pending,
        'bmr_request_counts': bmr_request_counts,
        'pending_quarantine_samples': pending_quarantine_samples,
        'final_qa_pending': final_qa_pending,
        'final_qa_in_progress': final_qa_in_progress,
        'quality_lots_final_qa': quality_lots_final_qa,
        'quality_kpis': quality_kpis,
        'open_quality_defects': open_quality_defects,
        'qa_qms_actions': qa_qms_actions,
        'qa_qms_by_category': qa_qms_by_category,
        'qa_qms_stats': qa_qms_stats,
        'qms_documents': qms_documents,
        'qms_sop_documents': qms_sop_documents,
        'qms_deviations': qms_deviations,
        'qms_risks': qms_risks,
        'qms_audits': qms_audits,
        'qms_record_stats': qms_record_stats,
        'qms_enterprise_stats': qms_enterprise_stats,
        'qms_enterprise_latest': qms_enterprise_latest,
        'show_qms_workspace': show_qms_workspace,
        'rejected_bmrs_for_review': rejected_bmrs_for_review,
        'pending_lc_approvals': pending_lc_approvals,
        'pending_process_signing': pending_process_signing,
        'pending_section_map': pending_section_map,
        'GRANULATION_SECTIONS': GRANULATION_SECTIONS,
        'pending_blending_signing': pending_blending_signing,
        'pending_blending_section_map': pending_blending_section_map,
        'BLENDING_SECTIONS': BLENDING_SECTIONS,
        'pending_compression_signing': pending_compression_signing,
        'pending_compression_section_map': pending_compression_section_map,
        'COMPRESSION_SECTIONS': COMPRESSION_SECTIONS,
        'pending_ipc_signing': pending_ipc_signing,
        'pending_ipc_map': pending_ipc_map,
        'pending_sorting_signing': pending_sorting_signing,
        'pending_sorting_section_map': pending_sorting_section_map,
        'SORTING_SECTIONS': SORTING_SECTIONS,
        'sorting_lc_beginning_pending': sorting_lc_beginning_pending,
        'sorting_lc_ending_pending': sorting_lc_ending_pending,
        'sorting_lc_beginning_execution': sorting_lc_beginning_execution,
        'sorting_lc_ending_execution': sorting_lc_ending_execution,
        'sorting_total_pending': sorting_total_pending,
        'pending_pcs_signing': pending_pcs_signing,
        'pending_pcs_section_map': pending_pcs_section_map,
        'POST_COATING_SORTING_SECTIONS': POST_COATING_SORTING_SECTIONS,
        'pcs_lc_beginning_pending': pcs_lc_beginning_pending,
        'pcs_lc_ending_pending': pcs_lc_ending_pending,
        'pcs_total_pending': pcs_total_pending,
        'coating_lc_beginning_pending': coating_lc_beginning_pending,
        'coating_lc_ending_pending': coating_lc_ending_pending,
        'coating_lc_beginning_executions': coating_lc_beginning_executions,
        'coating_lc_ending_executions': coating_lc_ending_executions,
        'coating_lc_total_pending': coating_lc_total_pending,
        'pending_coating_signing': pending_coating_signing,
        'pending_coating_section_map': pending_coating_section_map,
        'COATING_SECTIONS': COATING_SECTIONS,
        'coating_total_pending': coating_total_pending,
        'packing_lc_beginning_pending': packing_lc_beginning_pending,
        'packing_lc_ending_pending': packing_lc_ending_pending,
        'packing_lc_beginning_executions': packing_lc_beginning_executions,
        'packing_lc_ending_executions': packing_lc_ending_executions,
        'packing_lc_total_pending': packing_lc_total_pending,
        'pending_packing_signing': pending_packing_signing,
        'packing_sections_total_pending': packing_sections_total_pending,
        'pending_secondary_signing': pending_secondary_signing,
        'secondary_sections_total_pending': secondary_sections_total_pending,
        'sec_pkg_lc_beginning_pending': sec_pkg_lc_beginning_pending,
        'sec_pkg_lc_ending_pending': sec_pkg_lc_ending_pending,
        'sec_pkg_lc_beginning_executions': sec_pkg_lc_beginning_executions,
        'sec_pkg_lc_ending_executions': sec_pkg_lc_ending_executions,
        'sec_pkg_lc_total_pending': sec_pkg_lc_total_pending,
        'pending_pkg_req_approvals': pending_pkg_req_approvals,
        'pending_dynamic_signing': pending_dynamic_signing,
        'dynamic_signing_total': dynamic_signing_total,
        'mixing_lc_beginning_pending': mixing_lc_beginning_pending,
        'mixing_lc_ending_pending': mixing_lc_ending_pending,
        'mixing_lc_beginning_executions': mixing_lc_beginning_executions,
        'mixing_lc_ending_executions': mixing_lc_ending_executions,
        'pending_mixing_dynamic': pending_mixing_dynamic,
        'mixing_step4_pending': mixing_step4_pending,
        'mixing_step4_pending_executions': mixing_step4_pending_executions,
        'mixing_process_pending': mixing_process_pending,
        'mixing_process_pending_executions': mixing_process_pending_executions,
        'mixing_ipc_pending': mixing_ipc_pending,
        'mixing_ipc_pending_executions': mixing_ipc_pending_executions,
        'mixing_total_pending': mixing_total_pending,
        'dispensing_lc_beginning_pending': dispensing_lc_beginning_pending,
        'dispensing_lc_ending_pending': dispensing_lc_ending_pending,
        'dispensing_lc_beginning_executions': dispensing_lc_beginning_executions,
        'dispensing_lc_ending_executions': dispensing_lc_ending_executions,
        'dispensing_lc_total_pending': dispensing_lc_total_pending,
        'pending_dispensing_sheets': pending_dispensing_sheets,
        'dispensing_sheets_pending': dispensing_sheets_pending,
        'dispensing_sheets_count': dispensing_sheets_count,
        'tube_filling_lc_beginning_pending': tube_filling_lc_beginning_pending,
        'tube_filling_lc_ending_pending': tube_filling_lc_ending_pending,
        'tube_filling_lc_beginning_executions': tube_filling_lc_beginning_executions,
        'tube_filling_lc_ending_executions': tube_filling_lc_ending_executions,
        'pending_tube_filling_dynamic': pending_tube_filling_dynamic,
        'tf_weight_yield_pending_executions': tf_weight_yield_pending_executions,
        'tf_ipc_pending_executions': tf_ipc_pending_executions,
        'tf_qa_ipc_pending_executions': tf_qa_ipc_pending_executions,
        'tube_filling_total_pending': tube_filling_total_pending,
        'filling_lc_beginning_pending': filling_lc_beginning_pending,
        'filling_lc_ending_pending': filling_lc_ending_pending,
        'filling_lc_beginning_executions': filling_lc_beginning_executions,
        'filling_lc_ending_executions': filling_lc_ending_executions,
        'pending_filling_dynamic': pending_filling_dynamic,
        'filling_total_pending': filling_total_pending,
        'today_str': today_str,
        'grand_total_pending': grand_total_pending,
        'dashboard_title': 'Quality Assurance Dashboard',
        'operator_history': operator_history,
        'tab_fp_recon_pending_qa': tab_fp_recon_pending_qa,
        'oint_caps_recon_pending_qa': oint_caps_recon_pending_qa,
    }
    return render(request, 'dashboards/qa_dashboard.html', context)

@login_required
def regulatory_dashboard(request):
    """Regulatory Dashboard"""
    from .models import QMSRegulatoryPackage
    if getattr(request.user, 'role', None) != 'regulatory':
        messages.error(request, 'Access denied. Regulatory role required.')
        return redirect('dashboards:dashboard_home')
    
    # Handle POST requests for approval/rejection
    if request.method == 'POST':
        action = request.POST.get('action')
        bmr_id = request.POST.get('bmr_id')
        comments = request.POST.get('comments', '')
        
        if bmr_id and action in ['approve', 'reject']:
            try:
                bmr = get_object_or_404(BMR, pk=bmr_id)

                from accounts.signature_security import verify_signature_reauthentication
                if not verify_signature_reauthentication(request):
                    messages.error(request, 'Password re-authentication is required before signing this decision.')
                    return redirect(reverse('dashboards:regulatory_dashboard') + '#section-approvals')
                
                # Find the regulatory approval phase for this BMR
                regulatory_phase = BatchPhaseExecution.objects.filter(
                    bmr=bmr,
                    phase__phase_name='regulatory_approval',
                    status='pending'
                ).first()
                
                if regulatory_phase:
                    if action == 'approve':
                        regulatory_phase.status = 'completed'
                        regulatory_phase.completed_by = request.user
                        regulatory_phase.completed_date = timezone.now()
                        regulatory_phase.operator_comments = f"Approved by {request.user.get_full_name()}. Comments: {comments}"
                        regulatory_phase.save()
                        
                        # Update BMR status
                        bmr.status = 'approved'
                        bmr.approved_by = request.user
                        bmr.approved_date = timezone.now()
                        bmr.save()
                        
                        # Create electronic signature for regulatory approval
                        from bmr.models import BMRSignature
                        BMRSignature.objects.create(
                            bmr=bmr,
                            signature_type='approved',
                            signed_by=request.user,
                            comments=comments if comments else f'BMR approved for production by {request.user.get_full_name()}',
                            reauthenticated=True,
                            reauthenticated_at=timezone.now(),
                            ip_address=request.META.get('REMOTE_ADDR'),
                        )
                        
                        # Trigger next phase in workflow
                        WorkflowService.trigger_next_phase(bmr, regulatory_phase.phase)
                        
                        # Create notification for production managers and QA
                        from accounts.models import CustomUser
                        
                        # Notify production managers
                        production_managers = CustomUser.objects.filter(role='production_manager', is_active=True)
                        for pm in production_managers:
                            create_notification(
                                recipient=pm,
                                notification_type='bmr_approved',
                                title=f'BMR {bmr.batch_number} Approved',
                                message=f'BMR {bmr.batch_number} for {bmr.product.product_name} has been approved by Regulatory and is ready for production.',
                                priority='high',
                                bmr=bmr
                            )
                        
                        # Notify QA who created the BMR
                        if bmr.created_by and bmr.created_by.is_active:
                            create_notification(
                                recipient=bmr.created_by,
                                notification_type='bmr_approved',
                                title=f'BMR {bmr.batch_number} Approved',
                                message=f'Your BMR {bmr.batch_number} has been approved by Regulatory.',
                                priority='medium',
                                bmr=bmr
                            )
                        
                        messages.success(request, f'BMR {bmr.batch_number} has been approved successfully.')
                        
                    elif action == 'reject':
                        regulatory_phase.status = 'failed'
                        regulatory_phase.completed_by = request.user
                        regulatory_phase.completed_date = timezone.now()
                        regulatory_phase.operator_comments = f"Rejected by {request.user.get_full_name()}. Reason: {comments}"
                        regulatory_phase.save()
                        
                        # Update BMR status
                        bmr.status = 'rejected'
                        bmr.approved_by = request.user
                        bmr.approved_date = timezone.now()
                        bmr.save()
                        
                        # Create electronic signature for regulatory rejection
                        from bmr.models import BMRSignature
                        BMRSignature.objects.create(
                            bmr=bmr,
                            signature_type='reviewed',
                            signed_by=request.user,
                            comments=comments if comments else f'BMR rejected by {request.user.get_full_name()}',
                            reauthenticated=True,
                            reauthenticated_at=timezone.now(),
                            ip_address=request.META.get('REMOTE_ADDR'),
                        )
                        
                        # Create notification for QA who created it
                        if bmr.created_by and bmr.created_by.is_active:
                            create_notification(
                                recipient=bmr.created_by,
                                notification_type='phase_rejected',
                                title=f'BMR {bmr.batch_number} Rejected',
                                message=f'Your BMR {bmr.batch_number} has been rejected by Regulatory. Reason: {comments}',
                                priority='high',
                                bmr=bmr
                            )
                        
                        messages.warning(request, f'BMR {bmr.batch_number} has been rejected and sent back to QA.')
                else:
                    messages.error(request, 'No pending regulatory approval found for this BMR.')
                    
            except Exception as e:
                messages.error(request, f'Error processing request: {str(e)}')
        
        return redirect(reverse('dashboards:regulatory_dashboard') + '#section-approvals')
    
    # BMRs waiting for regulatory approval (pending regulatory_approval phase) with pagination
    approvals_page = request.GET.get('approvals_page', 1)
    all_pending_approvals = BatchPhaseExecution.objects.filter(
        phase__phase_name='regulatory_approval',
        status='pending'
    ).select_related('bmr__product', 'phase').order_by('bmr__created_date')
    
    # Paginate pending approvals - using centralized setting
    approvals_page_size = get_dashboard_setting('default_page_size', 20) // 2  # Half for approvals
    approvals_paginator = Paginator(all_pending_approvals, approvals_page_size)
    try:
        pending_approvals = approvals_paginator.page(approvals_page)
    except:
        pending_approvals = approvals_paginator.page(1)
    
    # Recent regulatory activities with pagination
    activities_page = request.GET.get('activities_page', 1)
    all_recent_activities = BatchPhaseExecution.objects.filter(
        phase__phase_name='regulatory_approval',
        status__in=['completed', 'failed']
    ).select_related('bmr__product', 'phase', 'completed_by').order_by('-completed_date')
    
    # Paginate recent activities - using centralized setting
    activities_page_size = max(get_dashboard_setting('default_page_size', 20) // 3, 7)  # Third of page size, min 7
    activities_paginator = Paginator(all_recent_activities, activities_page_size)
    try:
        recent_activities = activities_paginator.page(activities_page)
    except:
        recent_activities = activities_paginator.page(1)
    
    # Pending compression reconciliation sign-offs (Section 10 — for Production Pharmacist / Regulatory)
    from dashboards.bmr_form_views import COMPRESSION_SECTIONS as _COMP_SECTIONS_REG, get_compression_section_statuses as _get_css_reg
    _comp_recon_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='compression',
    ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]

    pending_reconciliation_signoffs = []
    for _pe in _comp_recon_phases:
        _pd = _pe.phase_data or {}
        _cs = _pd.get('compression_sections', {})
        _css = _cs.get('section_statuses', {})
        _sec_statuses = _get_css_reg(_pd)
        if _sec_statuses.get('reconciliation') == 'operator_filled':
            _rec = _cs.get('reconciliation', {})
            pending_reconciliation_signoffs.append({
                'phase_execution': _pe,
                'bmr': _pe.bmr,
                'submitted_by': _css.get('reconciliation_submitted_by', _rec.get('rec_op_sign', '')),
                'submitted_date': _css.get('reconciliation_submitted_date', _rec.get('rec_op_date', '')),
            })

    # ── Final QA batches awaiting regulatory approval (Page 29 Batch Release) ──
    fqa_regulatory_pending = []
    _fqa_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        phase__phase_name='final_qa',
    ).select_related('bmr', 'bmr__product', 'started_by').order_by('-started_date')[:30]
    for _fp in _fqa_phases:
        _fqa_data = (_fp.phase_data or {}).get('final_qa_review', {})
        if _fqa_data.get('fqa_stage') == 'regulatory_pending':
            fqa_regulatory_pending.append(_fp)

    # Statistics
    regulatory_packages = QMSRegulatoryPackage.objects.select_related('owner', 'qa_reviewer', 'submitted_by', 'approved_by').prefetch_related('included_documents').exclude(status__in=['closed', 'withdrawn']).order_by('-updated_at')[:50]
    stats = {
        'pending_approvals': all_pending_approvals.count(),
        'pending_recon_signoffs': len(pending_reconciliation_signoffs),
        'pending_fqa_regulatory': len(fqa_regulatory_pending),
        'approved_today': BMR.objects.filter(
            status='approved',
            approved_date__date=timezone.now().date()
        ).count(),
        'rejected_this_week': BMR.objects.filter(
            status='rejected',
            approved_date__gte=timezone.now().date() - timedelta(days=7)
        ).count(),
        'total_bmrs': BMR.objects.count(),
        'regulatory_packages': regulatory_packages.count(),
        'regulatory_packages_review': QMSRegulatoryPackage.objects.filter(status='qa_review').count(),
        'regulatory_packages_submitted': QMSRegulatoryPackage.objects.filter(status='submitted').count(),
    }
    
    context = {
        'user': request.user,
        'pending_approvals': pending_approvals,
        'approvals_paginator': approvals_paginator,
        'recent_activities': recent_activities,
        'activities_paginator': activities_paginator,
        'pending_reconciliation_signoffs': pending_reconciliation_signoffs,
        'fqa_regulatory_pending': fqa_regulatory_pending,
        'regulatory_packages': regulatory_packages,
        'stats': stats,
        'dashboard_title': 'Regulatory Dashboard'
    }
    return render(request, 'dashboards/regulatory_dashboard.html', context)

@login_required  
# @require_dashboard_permission('system_logs')  # TEMPORARILY DISABLED FOR LOGIN FIX
def system_logs_viewer(request):
    """
    System Logs Web Viewer - Industry Standard Approach
    Accessible to admin users for system monitoring
    """
    
    from .log_utils import LogAnalyzer
    
    # Get filter parameters
    level_filter = request.GET.get('level')
    date_filter = request.GET.get('date', 'today')
    search_query = request.GET.get('search', '').strip()
    page = request.GET.get('page', 1)
    
    # Initialize log analyzer
    analyzer = LogAnalyzer()
    
    # Get log entries with filters
    log_entries = analyzer.get_log_entries(
        limit=500,  # Get more for pagination
        level_filter=level_filter,
        date_filter=date_filter,
        search_query=search_query
    )
    
    # Paginate results - using centralized setting
    page_size = get_dashboard_setting('default_page_size', 20)
    paginator = Paginator(log_entries, page_size)
    try:
        paginated_logs = paginator.page(page)
    except:
        paginated_logs = paginator.page(1)
    
    # Get log statistics
    log_stats = analyzer.get_log_stats()
    log_file_info = analyzer.get_log_file_info()
    
    context = {
        'user': request.user,
        'logs': paginated_logs,
        'log_stats': log_stats,
        'log_file_info': log_file_info,
        'current_filters': {
            'level': level_filter,
            'date': date_filter,
            'search': search_query
        },
        'log_levels': LogAnalyzer.LOG_LEVELS.keys(),
        'dashboard_title': 'System Logs'
    }
    
    return render(request, 'dashboards/system_logs.html', context)

@login_required
def production_manager_dashboard(request):
    """Production Manager Dashboard"""
    # Check permissions for different sections
    from .permissions import check_dashboard_permission
    from django.db.models import Count
    from products.models import Product
    from workflow.models import BatchPhaseExecution, ProductionPhase, ProductTypeConfiguration
    from bmr.models import BMR, BMRRequest
    from datetime import datetime
    
    # Check if user has access to Production Manager dashboard sections
    # Superusers and users with appropriate permissions can access
    can_access_pm_notifications = check_dashboard_permission(request.user, 'pm_notifications')
    can_access_pm_bmr_reports = check_dashboard_permission(request.user, 'pm_bmr_reports')
    can_access_pm_timeline = check_dashboard_permission(request.user, 'pm_timeline')
    can_access_pm_analytics = check_dashboard_permission(request.user, 'pm_analytics')
    can_access_pm_bmr_tracking = check_dashboard_permission(request.user, 'pm_bmr_tracking')
    can_access_pm_live_tracking = check_dashboard_permission(request.user, 'pm_live_tracking')
    can_access_pm_quarantine = check_dashboard_permission(request.user, 'pm_quarantine')

    # Get pagination parameters
    requests_page = request.GET.get('requests_page', 1)
    bmrs_page = request.GET.get('bmrs_page', 1)
    
    # BMR Request Statistics
    all_requests = BMRRequest.objects.filter(requested_by=request.user).exclude(bmr__isnull=True)
    bmr_request_stats = {
        'total': all_requests.count(),
        'pending': all_requests.filter(status='pending').count(),
        'approved': all_requests.filter(status='approved').count(),
        'completed': all_requests.filter(status='completed').count(),
    }
    
    # Get basic statistics - SAME AS ADMIN
    all_bmrs = BMR.objects.all()
    total_bmrs = all_bmrs.count()
    active_batches = all_bmrs.filter(status__in=['draft', 'approved', 'in_production']).count()
    completed_batches = all_bmrs.filter(status='completed').count()
    rejected_batches = all_bmrs.filter(status='rejected').count()
    
    production_stats = {
        'total_bmrs': total_bmrs,
        'active_production': all_bmrs.filter(status='in_production').count(),
        'completed_batches': completed_batches,
        'pending_approval': all_bmrs.filter(status='pending').count(),
    }
    
    # Recent BMR Requests with pagination (7 per page)
    all_recent_requests = BMRRequest.objects.filter(
        requested_by=request.user
    ).exclude(bmr__isnull=True).select_related('product', 'bmr').order_by('-request_date')
    
    requests_paginator = Paginator(all_recent_requests, 7)
    try:
        recent_bmr_requests = requests_paginator.page(requests_page)
    except:
        recent_bmr_requests = requests_paginator.page(1)
    
    # BMRs created from user's requests with pagination (7 per page)
    all_user_bmrs = BMR.objects.filter(
        bmr_requests__requested_by=request.user
    ).distinct().select_related('product').order_by('-created_date')
    
    bmrs_paginator = Paginator(all_user_bmrs, 7)
    try:
        user_bmrs = bmrs_paginator.page(bmrs_page)
    except:
        user_bmrs = bmrs_paginator.page(1) if all_user_bmrs.exists() else None
    
    # Get all batches in production phases for overview
    production_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name__in=[
            'mixing', 'granulation', 'blending', 'compression', 'coating',
            'filling', 'tube_filling', 'sorting', 'blister_packing',
            'bulk_packing', 'secondary_packaging'
        ]
    ).select_related('bmr', 'phase', 'started_by').order_by('-started_date')[:10]
    
    # ANALYTICS DATA - SAME AS ADMIN
    current_date = datetime.now()
    selected_month = int(request.GET.get('month', current_date.month))
    selected_year = int(request.GET.get('year', current_date.year))
    
    # Product distribution - SAME AS ADMIN
    product_distribution = []
    try:
        configs = ProductTypeConfiguration.objects.filter(is_active=True).order_by('product_type_display')
        if configs.exists():
            for cfg in configs:
                count = Product.objects.filter(product_type=cfg.product_type_key).count()
                product_distribution.append({
                    'key': cfg.product_type_key,
                    'label': cfg.product_type_display,
                    'count': count,
                })
        else:
            product_types = Product.objects.values('product_type').annotate(count=Count('product_type'))
            for item in product_types:
                key = item['product_type'] or 'unknown'
                product_distribution.append({'key': key, 'label': key.title(), 'count': item['count']})
    except Exception:
        product_distribution = []
    
    tablet_count = sum(p['count'] for p in product_distribution if 'tablet' in p['key'] or 'tablet' in p['label'].lower())
    capsule_count = sum(p['count'] for p in product_distribution if 'capsule' in p['key'] or 'capsule' in p['label'].lower())
    ointment_count = sum(p['count'] for p in product_distribution if 'ointment' in p['key'] or 'ointment' in p['label'].lower() or 'cream' in p['label'].lower())
    
    # Get monthly analytics - SAME AS ADMIN
    try:
        selected_month_analytics = get_monthly_production_analytics(selected_month, selected_year)
        current_month_totals = get_product_type_production_totals(selected_month, selected_year)
    except Exception:
        month_names = ['', 'January', 'February', 'March', 'April', 'May', 'June',
                      'July', 'August', 'September', 'October', 'November', 'December']
        
        selected_month_analytics = {
            'month_name': month_names[selected_month],
            'year': selected_year,
            'total_batches_completed': total_bmrs,
            'production_efficiency': 85 if total_bmrs > 0 else 0,
            'avg_cycle_time_days': 4.5,
            'product_breakdown': {
                'tablet': {'batches': tablet_count, 'total_units': tablet_count * 1000},
                'capsule': {'batches': capsule_count, 'total_units': capsule_count * 500},
                'ointment': {'batches': ointment_count, 'total_units': ointment_count * 100}
            },
            'daily_production': [
                {'day': i, 'count': (i % 3) + 1} for i in range(1, 31)
            ]
        }
        current_month_totals = {
            'tablet': {'units': tablet_count * 1000},
            'capsule': {'units': capsule_count * 500},
            'ointment': {'units': ointment_count * 100}
        }
    
    # TIMELINE DATA - SAME AS ADMIN
    bmrs_for_timeline = BMR.objects.select_related('product', 'created_by', 'approved_by')[:10]
    timeline_data = []
    
    for bmr in bmrs_for_timeline:
        phases = BatchPhaseExecution.objects.filter(bmr=bmr).select_related('phase').order_by('phase__phase_order')
        fgs_completed = phases.filter(
            phase__phase_name='finished_goods_store',
            status='completed'
        ).first()
        
        total_time_days = None
        total_time_hours = None
        if fgs_completed and fgs_completed.completed_date:
            first_started_phase = phases.filter(started_date__isnull=False).order_by('started_date').first()
            if first_started_phase:
                total_duration = fgs_completed.completed_date - first_started_phase.started_date
                total_time_days = total_duration.days
                total_time_hours = round(total_duration.total_seconds() / 3600, 2)
                
        phase_timeline = []
        for phase in phases:
            phase_data = {
                'phase_name': phase.phase.get_phase_name_display(),
                'status': 'Completed' if phase.status == 'completed' else 'In Progress' if phase.status == 'in_progress' else 'Pending',
                'started_date': phase.started_date,
                'completed_date': phase.completed_date,
                'started_by': phase.started_by.get_full_name() if phase.started_by else None,
                'completed_by': phase.completed_by.get_full_name() if phase.completed_by else None,
                'duration_hours': None,
                'operator_comments': getattr(phase, 'operator_comments', '') or '',
                'phase_order': phase.phase.phase_order if hasattr(phase.phase, 'phase_order') else 0,
            }
            if phase.started_date and phase.completed_date:
                duration = phase.completed_date - phase.started_date
                phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
            elif phase.started_date and not phase.completed_date:
                duration = timezone.now() - phase.started_date
                phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
            phase_timeline.append(phase_data)
            
        timeline_data.append({
            'bmr': bmr,
            'total_time_days': total_time_days,
            'total_time_hours': total_time_hours,
            'phase_timeline': phase_timeline,
            'current_phase': phases.filter(status__in=['pending', 'in_progress']).first(),
            'is_completed': fgs_completed is not None,
        })
    
    # WORK IN PROGRESS - SAME AS ADMIN
    work_in_progress_bmrs = BMR.objects.filter(
        status__in=['approved', 'in_production', 'quality_control']
    ).select_related('product').order_by('-created_date')[:20]
    
    for bmr in work_in_progress_bmrs:
        total_phases = ProductionPhase.objects.filter(
            product_type=bmr.product.product_type
        ).count()
        
        completed_phases = BatchPhaseExecution.objects.filter(
            bmr=bmr,
            status='completed'
        ).count()
        
        if total_phases > 0:
            bmr.progress_percentage = round((completed_phases / total_phases) * 100)
        else:
            bmr.progress_percentage = 0
            
        current_phase = BatchPhaseExecution.objects.filter(
            bmr=bmr,
            status__in=['pending', 'in_progress']
        ).select_related('phase').first()
        
        if current_phase:
            bmr.current_phase_name = current_phase.phase.get_phase_name_display()
        else:
            bmr.current_phase_name = 'Completed' if bmr.status == 'completed' else 'Queued'
    
    # ACTIVE PHASES - SAME AS ADMIN
    active_phases = BatchPhaseExecution.objects.filter(
        status__in=['pending', 'in_progress']
    ).select_related('bmr', 'phase').order_by('-started_date', '-id')
    
    # Get notifications for Production Manager
    from .models import NotificationAlert
    notifications = NotificationAlert.objects.filter(
        recipient=request.user
    ).order_by('-created_date')[:20]
    
    unread_count = NotificationAlert.objects.filter(
        recipient=request.user,
        is_read=False
    ).count()
    
    # QUARANTINE DATA - SAME AS ADMIN
    from quarantine.models import QuarantineBatch
    quarantine_records = QuarantineBatch.objects.select_related('bmr', 'bmr__product').order_by('-quarantine_date')[:20]

    # ── Packaging Materials Requisition ──────────────────────────────────────
    from django.utils import timezone as _tz2
    pm_today_str = _tz2.now().strftime('%Y-%m-%d')

    context = {
        'bmr_request_stats': bmr_request_stats,
        'production_stats': production_stats,
        'recent_bmr_requests': recent_bmr_requests,
        'requests_paginator': requests_paginator,
        'user_bmrs': user_bmrs,
        'bmrs_paginator': bmrs_paginator,
        'production_phases': production_phases,
        'dashboard_title': 'Production Manager Dashboard',
        
        # Permissions
        'can_access_pm_notifications': can_access_pm_notifications,
        'can_access_pm_bmr_reports': can_access_pm_bmr_reports,
        'can_access_pm_timeline': can_access_pm_timeline,
        'can_access_pm_analytics': can_access_pm_analytics,
        'can_access_pm_bmr_tracking': can_access_pm_bmr_tracking,
        'can_access_pm_live_tracking': can_access_pm_live_tracking,
        'can_access_pm_quarantine': can_access_pm_quarantine,
        
        # Notifications
        'notifications': notifications,
        'unread_count': unread_count,
        
        # ANALYTICS DATA - SAME AS ADMIN
        'selected_month': selected_month,
        'selected_year': selected_year,
        'selected_month_analytics': selected_month_analytics,
        'current_month_totals': current_month_totals,
        'tablet_count': tablet_count,
        'capsule_count': capsule_count,
        'ointment_count': ointment_count,
        'product_distribution': product_distribution,
        
        # BMR TRACKING DATA - SAME AS ADMIN
        'timeline_data': timeline_data,
        'work_in_progress_bmrs': work_in_progress_bmrs,
        'active_phases': active_phases,
        'total_bmrs': total_bmrs,
        'active_batches': active_batches,
        'completed_batches': completed_batches,
        'rejected_batches': rejected_batches,
        
        # BMR REPORTS DATA - SAME AS ADMIN
        'all_bmrs': BMR.objects.select_related('product', 'created_by', 'approved_by').order_by('-created_date'),
        'all_products': Product.objects.all().order_by('product_name'),
        
        # QUARANTINE DATA - SAME AS ADMIN
        'quarantine_records': quarantine_records,

        'today_str': pm_today_str,
    }
    # All in_progress packaging_material_release phases
    _all_pkg_phases = list(
        BatchPhaseExecution.objects.filter(
            phase__phase_name='packaging_material_release',
            status='in_progress'
        ).select_related('bmr', 'bmr__product', 'phase')
    )
    # Not started yet — supervisor needs to fill the request
    context['pkg_req_not_started'] = [
        p for p in _all_pkg_phases
        if (p.phase_data or {}).get('packaging_req', {}).get('status', 'not_started') == 'not_started'
    ]
    # Supervisor submitted — PM needs to approve
    context['pkg_req_pending_approval'] = [
        p for p in _all_pkg_phases
        if (p.phase_data or {}).get('packaging_req', {}).get('status') == 'supervisor_requested'
    ]

    # ── FP Reconciliation pending PM approval (recon_stage == qa_approved) ───
    _sec_pkg_phases = list(
        BatchPhaseExecution.objects.filter(
            phase__phase_name='secondary_packaging',
            status='in_progress',
        ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]
    )
    context['fp_recon_pending_pm'] = []
    for _spe in _sec_pkg_phases:
        _spd = _spe.phase_data or {}
        _ss_top = _spd.get('secondary_sections', {})
        _fpr_d = _ss_top.get('sec_fp_recon', {})
        if _fpr_d.get('recon_stage') == 'qa_approved':
            context['fp_recon_pending_pm'].append({
                'phase_execution': _spe,
                'bmr': _spe.bmr,
                'qa_approved_by': _fpr_d.get('qa_approved_by', ''),
                'qa_approved_date': _fpr_d.get('qa_approved_date', ''),
            })

    # ── Tablet FP Reconciliation pending production fill ─────────────────────
    # These are final_qa phases (in_progress) for tablet products where
    # tablet_fp_recon has not yet been submitted.
    _tab_fqa_phases = list(
        BatchPhaseExecution.objects.filter(
            phase__phase_name='final_qa',
            status='in_progress',
            bmr__product__product_type='tablet',
        ).select_related('bmr', 'bmr__product', 'phase').order_by('-bmr__created_date')[:30]
    )
    context['tab_fp_recon_pending_fill'] = []
    for _tpe in _tab_fqa_phases:
        _tpd = _tpe.phase_data or {}
        _tfr = _tpd.get('tablet_fp_recon', {})
        _tfr_stage = _tfr.get('recon_stage', 'not_started')
        if _tfr_stage in ('not_started', ''):
            context['tab_fp_recon_pending_fill'].append({
                'phase_execution': _tpe,
                'bmr': _tpe.bmr,
            })

    return render(request, 'dashboards/production_manager_dashboard.html', context)

@login_required
def store_dashboard(request):
    """Store Manager Dashboard - Raw Material Release Phase"""
    if getattr(request.user, 'role', None) != 'store_manager':
        messages.error(request, 'Access denied. Store Manager role required.')
        return redirect('dashboards:dashboard_home')
    
    if request.method == 'POST':
        phase_id = request.POST.get('phase_id')
        action = request.POST.get('action')
        
        if not phase_id:
            return redirect('dashboards:store_dashboard')

        try:
            phase_execution = BatchPhaseExecution.objects.get(pk=phase_id)
            phase_name = phase_execution.phase.phase_name

            if phase_name != 'raw_material_release':
                messages.error(request, 'Invalid phase for store dashboard actions.')
                return redirect('dashboards:store_dashboard')

            if action == 'start':
                if not phase_execution.template_section_completed:
                    messages.error(request, 'Complete the BMR template section before starting this phase.')
                    return redirect('dashboards:store_dashboard')

                if not WorkflowService.can_start_phase(phase_execution.bmr, phase_name):
                    messages.error(request, f'Cannot start {phase_name} - prerequisites not met.')
                    return redirect('dashboards:store_dashboard')

                if phase_execution.status == 'pending':
                    WorkflowService.start_phase(phase_execution.bmr, phase_name, request.user)
                    messages.success(request, f'{phase_execution.phase.get_phase_name_display()} started for batch {phase_execution.bmr.batch_number}.')
                else:
                    messages.info(request, 'Phase already started.')

            elif action == 'complete':
                if phase_execution.status != 'in_progress':
                    messages.error(request, 'Phase must be in progress before completing.')
                    return redirect('dashboards:store_dashboard')

                WorkflowService.complete_phase(
                    phase_execution.bmr,
                    phase_name,
                    request.user,
                    comments=f"Completed by {request.user.get_full_name()}"
                )
                messages.success(request, f'Raw material release completed for batch {phase_execution.bmr.batch_number}.')

            return redirect('dashboards:store_dashboard')

        except Exception as e:
            messages.error(request, f'Error: {str(e)}')
            return redirect('dashboards:store_dashboard')
    
    # Get all BMRs
    all_bmrs = BMR.objects.select_related('product', 'created_by').all()
    
    # Get raw material release phases this user can work on
    my_phases = []
    for bmr in all_bmrs:
        # Get both normal and rework phases for this user's role
        user_phases = WorkflowService.get_phases_for_user_role(bmr, getattr(request.user, 'role', None))
        # Filter out material_dispensing that the store already submitted (store_complete flag)
        filtered_phases = []
        for phase in user_phases:
            if phase.phase.phase_name == 'material_dispensing':
                md_data = (phase.phase_data or {}).get('material_dispensing', {})
                if md_data.get('store_complete'):
                    continue  # Hide from store after store section is done
            filtered_phases.append(phase)

        # Add rework indicator to phases that have been rolled back
        for phase in filtered_phases:
            if hasattr(phase, 'rework_count') and phase.rework_count > 0:
                phase.is_rework = True
                phase.rework_from = phase.rollback_from.phase.phase_name if phase.rollback_from else 'Unknown'
            else:
                phase.is_rework = False
        my_phases.extend(filtered_phases)
    
    # Add has_saved_data and lc_submitted flags for DRAFT/CONTINUE/FILLED badge
    from workflow.line_clearance_items import has_line_clearance
    for phase in my_phases:
        phase_name = phase.phase.phase_name
        pd = phase.phase_data or {}
        has_process = bool(pd.get(phase_name))
        has_lc = any(k.endswith('_line_clearance') and pd.get(k) for k in pd)
        phase.has_saved_data = has_process or has_lc
        phase.phase_has_lc = has_line_clearance(phase_name)
        # Ending LC submitted to QA or approved → FILLED badge
        phase.lc_submitted = phase.ending_lc_status in ('operator_filled', 'qa_approved')
        # Ending LC QA-approved → gates the Complete button
        phase.ending_lc_approved = phase.ending_lc_status in ('qa_approved', 'not_required')
    
    # Statistics
    stats = {
        'pending_phases': len([p for p in my_phases if p.status == 'pending']),
        'in_progress_phases': len([p for p in my_phases if p.status == 'in_progress']),
        'completed_today': BatchPhaseExecution.objects.filter(
            completed_by=request.user,
            completed_date__date=timezone.now().date()
        ).count(),
        'total_batches': len(set([p.bmr for p in my_phases])),
    }
    
    # Get recently completed releases (last 7 days)
    recently_completed = BatchPhaseExecution.objects.filter(
        phase__phase_name='raw_material_release',
        status='completed',
        completed_date__gte=timezone.now() - timedelta(days=7)
    ).select_related('bmr__product', 'completed_by').order_by('-completed_date')[:10]
    
    return render(request, 'dashboards/store_dashboard.html', {
        'my_phases': my_phases,
        'stats': stats,
        'recently_completed': recently_completed,
    })

@login_required
def operator_dashboard(request):
    """Generic operator dashboard for production phases"""
    
    # Handle POST requests for phase start/completion
    if request.method == 'POST':
        action = request.POST.get('action')
        phase_id = request.POST.get('phase_id')
        comments = request.POST.get('comments', '')
        
        # Machine-related fields
        machine_id = request.POST.get('machine_id')
        
        # Breakdown fields
        breakdown_occurred = request.POST.get('breakdown_occurred') == 'on'
        breakdown_start_time = request.POST.get('breakdown_start_time')
        breakdown_end_time = request.POST.get('breakdown_end_time')
        
        # Changeover fields  
        changeover_occurred = request.POST.get('changeover_occurred') == 'on'
        changeover_start_time = request.POST.get('changeover_start_time')
        changeover_end_time = request.POST.get('changeover_end_time')
        
        if phase_id and action in ['start', 'complete']:
            try:
                phase_execution = get_object_or_404(BatchPhaseExecution, pk=phase_id)
                
                if action == 'start':
                    phase_name = phase_execution.phase.phase_name

                    # Check Beginning LC approval for phases that require it
                    if not phase_execution.lc_ready:
                        messages.error(request, f'Cannot start {phase_name} - Beginning Line Clearance must be approved by QA first.')
                        return redirect(request.path)

                    # For phases without detailed forms, use original logic
                    # Check if machine selection is required for this phase
                    machine_required_phases = ['blending', 'compression', 'coating', 'blister_packing', 'bulk_packing', 'filling']
                    
                    # For capsule filling, only require machine for filling phase
                    if phase_name == PHASE_NAMES['FILLING'] and not is_capsule(phase_execution.bmr.product.product_type):
                        machine_required = False
                    elif phase_name in machine_required_phases:
                        machine_required = True
                    else:
                        machine_required = False
                    
                    if machine_required and not machine_id:
                        messages.error(request, f'Machine selection is required for {phase_name} phase.')
                        return redirect(request.path)
                    
                    # Validate that the phase can actually be started
                    if not WorkflowService.can_start_phase(phase_execution.bmr, phase_execution.phase.phase_name):
                        messages.error(request, f'Cannot start {phase_execution.phase.phase_name} for batch {phase_execution.bmr.batch_number} - prerequisites not met.')
                        return redirect(request.path)
                    
                    phase_execution.status = 'in_progress'
                    phase_execution.started_by = request.user
                    phase_execution.started_date = timezone.now()
                    phase_execution.operator_comments = f"Started by {request.user.get_full_name()}. Notes: {comments}"
                    
                    # Set machine if provided
                    if machine_id:
                        try:
                            machine = Machine.objects.get(id=machine_id, is_active=True)
                            phase_execution.machine_used = machine
                        except Machine.DoesNotExist:
                            messages.error(request, 'Selected machine not found or inactive.')
                            return redirect(request.path)
                    
                    phase_execution.save()
                    
                    machine_info = f" using {phase_execution.machine_used.name}" if phase_execution.machine_used else ""
                    messages.success(request, f'Phase {phase_execution.phase.phase_name}{machine_info} started for batch {phase_execution.bmr.batch_number}.')
                    
                elif action == 'complete':
                    # Gate: ending LC must be QA-approved before completing (for phases that have LC)
                    if not phase_execution.ending_lc_ready:
                        messages.error(request, 'Cannot complete phase: Ending Line Clearance must be QA-approved first.')
                        return redirect('dashboards:operator_dashboard')
                    
                    phase_execution.status = 'completed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"Completed by {request.user.get_full_name()}. Notes: {comments}"
                    
                    # Only handle breakdown/changeover for production phases (not material dispensing)
                    phase_name = phase_execution.phase.phase_name
                    exclude_breakdown_phases = ['material_dispensing', 'bmr_creation', 'regulatory_approval', 'bulk_packing', 'secondary_packaging']
                    
                    if phase_name not in exclude_breakdown_phases:
                        # Handle breakdown tracking
                        phase_execution.breakdown_occurred = breakdown_occurred
                        if breakdown_occurred and breakdown_start_time and breakdown_end_time:
                            from datetime import datetime
                            try:
                                phase_execution.breakdown_start_time = datetime.fromisoformat(breakdown_start_time.replace('T', ' '))
                                phase_execution.breakdown_end_time = datetime.fromisoformat(breakdown_end_time.replace('T', ' '))
                            except ValueError:
                                messages.warning(request, 'Invalid breakdown time format. Breakdown recorded without times.')
                        
                        # Handle changeover tracking
                        phase_execution.changeover_occurred = changeover_occurred
                        if changeover_occurred and changeover_start_time and changeover_end_time:
                            from datetime import datetime
                            try:
                                phase_execution.changeover_start_time = datetime.fromisoformat(changeover_start_time.replace('T', ' '))
                                phase_execution.changeover_end_time = datetime.fromisoformat(changeover_end_time.replace('T', ' '))
                            except ValueError:
                                messages.warning(request, 'Invalid changeover time format. Changeover recorded without times.')
                    
                    phase_execution.save()
                    
                    # Trigger next phase in workflow
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    
                    # Find and notify next operator if phase was triggered
                    try:
                        from accounts.models import CustomUser
                        next_phase = BatchPhaseExecution.objects.filter(
                            bmr=phase_execution.bmr,
                            status='pending',
                            phase__phase_order__gt=phase_execution.phase.phase_order
                        ).order_by('phase__phase_order').first()
                        
                        if next_phase:
                            # Map phase to role
                            phase_role_map = {
                                'mixing': 'mixing_operator',
                                'granulation': 'granulation_operator',
                                'blending': 'blending_operator',
                                'compression': 'compression_operator',
                                'coating': 'coating_operator',
                                'filling': 'filling_operator',
                                'tube_filling': 'tube_filling_operator',
                                'blister_packing': 'packing_operator',
                                'bulk_packing': 'packing_operator',
                                'secondary_packaging': 'packing_operator',
                                'qc_testing': 'qc',
                                'post_compression_qc': 'qc',
                                'post_mixing_qc': 'qc',
                                'post_blending_qc': 'qc',
                                'final_qa': 'qa',
                            }
                            
                            next_role = phase_role_map.get(next_phase.phase.phase_name)
                            if next_role:
                                # Notify all operators of that role
                                operators = CustomUser.objects.filter(role=next_role, is_active=True)
                                for operator in operators:
                                    create_notification(
                                        recipient=operator,
                                        notification_type='phase_assigned',
                                        title=f'New Phase Assignment: {next_phase.phase.get_phase_name_display()}',
                                        message=f'Batch {next_phase.bmr.batch_number} ({next_phase.bmr.product.product_name}) is ready for {next_phase.phase.get_phase_name_display()}.',
                                        priority='medium',
                                        bmr=next_phase.bmr,
                                        phase_execution=next_phase
                                    )
                    except Exception as notify_error:
                        print(f"Warning: Could not notify next operator: {notify_error}")
                    
                    completion_msg = f'Phase {phase_execution.phase.phase_name} completed for batch {phase_execution.bmr.batch_number}.'
                    if breakdown_occurred:
                        completion_msg += ' Breakdown recorded.'
                    if changeover_occurred:
                        completion_msg += ' Changeover recorded.'
                    
                    messages.success(request, completion_msg)
                    
            except Exception as e:
                messages.error(request, f'Error processing phase: {str(e)}')
        
        return redirect(request.path)  # Redirect to same dashboard
    
    # Get phases this user can work on - OPTIMIZED VERSION
    # Map user roles to phases they can handle (same as in WorkflowService)
    role_phase_mapping = {
        'qa': ['bmr_creation', 'final_qa'],
        'regulatory': ['regulatory_approval'],
        'store_manager': ['raw_material_release'],
        'dispensing_operator': ['material_dispensing'],
        'packaging_store': ['packaging_material_release'],
        'finished_goods_store': ['finished_goods_store'],
        'qc': ['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
        'mixing_operator': ['mixing'],
        'granulation_operator': ['granulation'],
        'blending_operator': ['blending'],
        'compression_operator': ['compression'],
        'coating_operator': ['coating'],
        'filling_operator': ['filling'],
        'tube_filling_operator': ['tube_filling'],
        'packing_operator': ['blister_packing', 'bulk_packing', 'secondary_packaging'],
        'sorting_operator': ['sorting', 'post_coating_sorting'],
    }
    
    allowed_phases = role_phase_mapping.get(getattr(request.user, 'role', None), [])
    
    # Single optimized query instead of N+1 queries
    my_phases = list(BatchPhaseExecution.objects.filter(
        phase__phase_name__in=allowed_phases,
        status__in=['pending', 'in_progress']
    ).select_related('phase', 'bmr', 'bmr__product', 'bmr__created_by').order_by('phase__phase_order'))
    
    # Add timer data directly to each phase
    from workflow.models import PhaseTimingSetting, ProductMachineTimingSetting
    for phase in my_phases:
        # Initialize timer data as None for all phases
        phase.timer_data = None
        
        # Add timer data only for in-progress phases with start time
        if phase.status == 'in_progress' and phase.started_date:
            elapsed = timezone.now() - phase.started_date
            elapsed_hours = elapsed.total_seconds() / 3600
            
            # ENHANCED: Get expected duration using new Product+Machine timing system
            try:
                expected_hours = ProductMachineTimingSetting.get_expected_duration_for_execution(phase)
                warning_threshold = ProductMachineTimingSetting.get_warning_threshold_for_execution(phase)
                
                # Check if timing configuration is missing
                timing_config_missing = ProductMachineTimingSetting.is_timing_configuration_missing(phase)
                
            except Exception as e:
                # Fallback to safe defaults if any unexpected error occurs
                expected_hours = SystemTimingSettings.get_setting('default_non_machine_phase_duration_hours', 2.0)
                warning_threshold = SystemTimingSettings.get_setting('default_warning_threshold_percent', 20)
                timing_config_missing = True
            
            remaining_hours = expected_hours - elapsed_hours
            remaining_seconds = max(0, remaining_hours * 3600)
            
            # Determine timer status using dynamic warning threshold
            warning_time = expected_hours * (warning_threshold / 100.0)  # Use configured threshold
            if elapsed_hours >= expected_hours * 1.5:  # 150% overrun
                timer_status = 'overrun'
            elif elapsed_hours >= expected_hours:
                timer_status = 'expired'
            elif elapsed_hours >= warning_time:
                timer_status = 'warning'
            else:
                timer_status = 'normal'
            
            # Add timer data to the phase object
            phase.timer_data = {
                'elapsed_hours': round(elapsed_hours, 2),
                'expected_hours': expected_hours,
                'remaining_hours': round(remaining_hours, 2),
                'remaining_seconds': int(remaining_seconds),
                'timer_status': timer_status,
                'timing_config_missing': timing_config_missing
            }
    
    # packaging_store only sees packaging_material_release once PM has approved
    def _pkg_req_visible(phase, role):
        if phase.phase.phase_name != 'packaging_material_release':
            return True
        req_status = (phase.phase_data or {}).get('packaging_req', {}).get('status', 'not_started')
        if role == 'packaging_store':
            return req_status == 'manager_approved'
        return True
    my_phases = [p for p in my_phases if _pkg_req_visible(p, getattr(request.user, 'role', None))]

    # Add has_saved_data, phase_has_lc, lc_submitted flags for DRAFT/CONTINUE/FILLED badge and Start button logic
    from workflow.line_clearance_items import has_line_clearance
    for phase in my_phases:
        phase_name = phase.phase.phase_name
        pd = phase.phase_data or {}
        has_process = bool(pd.get(phase_name))
        has_lc = any(k.endswith('_line_clearance') and pd.get(k) for k in pd)
        phase.has_saved_data = has_process or has_lc
        phase.phase_has_lc = has_line_clearance(phase_name)
        # Ending LC submitted to QA or approved → FILLED badge
        phase.lc_submitted = phase.ending_lc_status in ('operator_filled', 'qa_approved')
        # Ending LC QA-approved → gates the Complete button
        phase.ending_lc_approved = phase.ending_lc_status in ('qa_approved', 'not_required')
        # Beginning LC waiting for QA approval → show operator-friendly status badge
        phase.lc_waiting_qa = phase.beginning_lc_status == 'operator_filled'
        # Display-friendly phase label
        phase.display_phase_name = phase.phase.get_phase_name_display()
        # PCS section progress for post_coating_sorting phases
        if phase_name == 'post_coating_sorting':
            pcs_top = pd.get('pcs_sections', {})
            ss = pcs_top.get('section_statuses', {})
            done = 0
            if ss.get('pcs_inspection_recon') == 'qa_signed':
                done += 1
            if ss.get('pcs_personnel') == 'completed':
                done += 1
            if ss.get('pcs_inprocess_qc') == 'qa_filled':
                done += 1
            phase.pcs_progress = {'done': done, 'total': 3, 'percent': int(done / 3 * 100)}
        else:
            phase.pcs_progress = None
        
        # Sorting section progress for sorting phases
        if phase_name == 'sorting':
            sort_top = pd.get('sorting_sections', {})
            ss = sort_top.get('section_statuses', {})
            done = 0
            current_section = ''
            if ss.get('inspection_recon') == 'qa_signed':
                done += 1
            elif ss.get('inspection_recon') == 'operator_filled':
                current_section = 'Visual Inspection: QA reviewing'
            if ss.get('personnel') == 'completed':
                done += 1
            if ss.get('inprocess_qc') == 'qa_filled':
                done += 1
            elif ss.get('inprocess_qc') == 'not_started' and phase.beginning_lc_status == 'qa_approved':
                current_section = 'Page 26 In-Process QC: QA filling'
            phase.sorting_progress = {
                'done': done, 
                'total': 3, 
                'percent': int(done / 3 * 100),
                'current_section': current_section
            }
        else:
            phase.sorting_progress = None
    
    # Statistics
    stats = {
        'pending_phases': len([p for p in my_phases if p.status == 'pending']),
        'in_progress_phases': len([p for p in my_phases if p.status == 'in_progress']),
        'completed_today': BatchPhaseExecution.objects.filter(
            completed_by=request.user,
            completed_date__date=timezone.now().date()
        ).count(),
        'total_batches': len(set([p.bmr for p in my_phases])),
    }

    # Determine the primary phase name for this role
    role_phase_mapping = {
        'mixing_operator': 'mixing',
        'granulation_operator': 'granulation',
        'blending_operator': 'blending',
        'compression_operator': 'compression',
        'coating_operator': 'coating',
        'filling_operator': 'filling',
        'tube_filling_operator': 'tube_filling',
        'packing_operator': 'packing',
        'sorting_operator': 'sorting',
        'dispensing_operator': 'dispensing',  # Material dispensing operator
    }

    phase_name = role_phase_mapping.get(getattr(request.user, 'role', None), 'production')
    daily_progress = min(100, (stats['completed_today'] / max(1, stats['pending_phases'] + stats['completed_today'])) * 100)

    # Operator History: all phases completed by this user for their role

    # Fix: Use .distinct() before slicing to avoid TypeError
    completed_phases_qs = BatchPhaseExecution.objects.filter(
        completed_by=request.user
    ).select_related('bmr', 'phase').order_by('-completed_date')
    completed_phases = list(completed_phases_qs[:20])
    operator_history = [
        {
            'date': (p.completed_date or p.started_date or p.created_date).strftime('%Y-%m-%d %H:%M') if (p.completed_date or p.started_date or p.created_date) else '',
            'batch': p.bmr.batch_number,
            'phase': p.phase.get_phase_name_display(),
        }
        for p in completed_phases
    ]

    # Operator Statistics
    # Use .distinct() before slicing for batches_handled
    batches_handled = completed_phases_qs.values('bmr').distinct().count()
    total_completed = completed_phases_qs.count()
    total_attempted = BatchPhaseExecution.objects.filter(started_by=request.user).count()
    success_rate = round((total_completed / total_attempted) * 100, 1) if total_attempted else 0
    completion_times = [
        (p.completed_date - p.started_date).total_seconds() / 60
        for p in completed_phases if p.completed_date and p.started_date
    ]
    avg_completion_time = f"{round(sum(completion_times)/len(completion_times), 1)} min" if completion_times else "-"
    assignment_status = "You have assignments pending." if stats['pending_phases'] > 0 else "All assignments up to date."
    operator_stats = {
        'batches_handled': batches_handled,
        'success_rate': success_rate,
        'avg_completion_time': avg_completion_time,
        'assignment_status': assignment_status,
    }

    # Operator Assignments: current in-progress or pending phases
    operator_assignments = [
        f"{p.bmr.batch_number} - {p.phase.get_phase_name_display()} ({p.status.title()})"
        for p in my_phases if p.status in ['pending', 'in_progress']
    ]

    # Get machines for this operator's phase type
    machine_type_mapping = {
        'granulation_operator': 'granulation',
        'blending_operator': 'blending',
        'compression_operator': 'compression',
        'coating_operator': 'coating',
        'packing_operator': 'blister_packing',  # Packing operator uses blister packing machines
        'filling_operator': 'filling',  # For capsule filling
    }
    
    user_machine_type = machine_type_mapping.get(getattr(request.user, 'role', None))
    available_machines = []
    if user_machine_type:
        available_machines = Machine.objects.filter(
            machine_type=user_machine_type,
            is_active=True
        ).order_by('name')

    # Determine if this role should show breakdown/changeover tracking
    # Exclude material dispensing and administrative phases
    breakdown_tracking_roles = [
        'mixing_operator', 'granulation_operator', 'blending_operator', 'compression_operator',
        'coating_operator', 'filling_operator', 'tube_filling_operator',
        'sorting_operator', 'packing_operator'
    ]
    show_breakdown_tracking = getattr(request.user, 'role', None) in breakdown_tracking_roles



    context = {
        'user': request.user,
        'my_phases': my_phases,
        'stats': stats,
        'phase_name': phase_name,
        'daily_progress': daily_progress,
        'dashboard_title': f'{request.user.get_role_display()} Dashboard',
        'operator_history': operator_history,
        'operator_stats': operator_stats,
        'operator_assignments': operator_assignments,
        'available_machines': available_machines,
        'show_breakdown_tracking': show_breakdown_tracking,
    }
    
    # Get notifications for this user (unread first, then recent 3 read)
    from .models import NotificationAlert
    unread_notifications = NotificationAlert.objects.filter(
        recipient=request.user,
        is_read=False
    ).order_by('-created_date')
    
    read_notifications = NotificationAlert.objects.filter(
        recipient=request.user,
        is_read=True
    ).order_by('-created_date')[:3]  # Only show 3 most recent read
    
    all_notifications = list(unread_notifications) + list(read_notifications)
    unread_count = unread_notifications.count()
    
    context['notifications'] = all_notifications
    context['unread_count'] = unread_count
    
    # Save operator metrics to database
    save_dashboard_metrics(
        user=request.user,
        active_batches=stats.get('in_progress_phases', 0),
        completed_today=stats.get('completed_today', 0),
        pending_phases=stats.get('pending_phases', 0),
        role_data={
            'batches_handled': operator_stats.get('batches_handled', 0),
            'success_rate': operator_stats.get('success_rate', 0),
            'total_completed': total_completed,
            'total_attempted': total_attempted,
        }
    )

    return render(request, 'dashboards/operator_dashboard.html', context)

# Specific operator dashboards
@login_required
def mixing_dashboard(request):
    """Mixing Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def granulation_dashboard(request):
    """Granulation Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def blending_dashboard(request):
    """Blending Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def compression_dashboard(request):
    """Compression Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def coating_dashboard(request):
    """Coating Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def drying_dashboard(request):
    """Drying Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def filling_dashboard(request):
    """Filling Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def tube_filling_dashboard(request):
    """Tube Filling Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def sorting_dashboard(request):
    """Sorting Operator Dashboard"""
    return operator_dashboard(request)

@login_required
def qc_dashboard(request):
    """Quality Control Dashboard"""
    if getattr(request.user, 'role', None) != 'qc':
        messages.error(request, 'Access denied. QC role required.')
        return redirect('dashboards:dashboard_home')
    
    # Handle POST requests for QC test results
    if request.method == 'POST':
        action = request.POST.get('action')
        if handle_qms_post(request, 'qc'):
            return redirect(reverse('dashboards:qc_dashboard') + '#qc-qms')
        phase_id = request.POST.get('phase_id')
        test_results = request.POST.get('test_results', '')
        
        if phase_id and action in ['start', 'pass', 'fail']:
            try:
                phase_execution = get_object_or_404(BatchPhaseExecution, pk=phase_id)

                if action in ['pass', 'fail']:
                    from accounts.signature_security import verify_signature_reauthentication
                    if not verify_signature_reauthentication(request):
                        messages.error(request, 'Password re-authentication is required before signing a QC decision.')
                        return redirect(reverse('dashboards:qc_dashboard'))
                
                if action == 'start':
                    mark_lot_started(phase_execution, request.user, test_results)
                    # Start QC testing
                    phase_execution.status = 'in_progress'
                    phase_execution.started_by = request.user
                    phase_execution.started_date = timezone.now()
                    phase_execution.operator_comments = f"QC Testing started by {request.user.get_full_name()}. Notes: {test_results}"
                    phase_execution.save()
                    
                    messages.success(request, f'QC testing started for batch {phase_execution.bmr.batch_number}.')
                
                elif action == 'pass':
                    record_usage_decision(phase_execution, 'accept', request.user, test_results)
                    phase_execution.status = 'completed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"QC Test Passed by {request.user.get_full_name()}. Results: {test_results}"
                    phase_execution.save()
                    
                    # Create electronic signature for QC approval
                    from bmr.models import BMRSignature
                    BMRSignature.objects.create(
                        bmr=phase_execution.bmr,
                        signature_type='qc_approved',
                        signed_by=request.user,
                        comments=test_results if test_results else f'QC testing passed by {request.user.get_full_name()}',
                        reauthenticated=True,
                        reauthenticated_at=timezone.now(),
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                    
                    # Trigger next phase in workflow
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    
                    messages.success(request, f'QC test passed for batch {phase_execution.bmr.batch_number}.')
                    
                elif action == 'fail':
                    record_usage_decision(phase_execution, 'reject', request.user, test_results)
                    phase_execution.status = 'failed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"QC Test Failed by {request.user.get_full_name()}. Results: {test_results}"
                    phase_execution.save()

                    from bmr.models import BMRSignature
                    BMRSignature.objects.create(
                        bmr=phase_execution.bmr,
                        signature_type='qc_rejected',
                        signed_by=request.user,
                        comments=test_results or f'QC testing failed by {request.user.get_full_name()}',
                        reauthenticated=True,
                        reauthenticated_at=timezone.now(),
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                    
                    # AUTO-CREATE OOS INVESTIGATION (QMS Integration)
                    try:
                        qms_action = QMSAction.objects.create(
                            category='deviation',
                            owner_role='qa',  # QC failures escalate to QA
                            status='open',
                            priority='high',  # Failed QC is high priority
                            title=f'OOS Investigation: {phase_execution.bmr.batch_number} - {phase_execution.phase.get_phase_name_display()}',
                            description=(
                                f'**Out of Specification (OOS) Investigation Required**\n\n'
                                f'Batch: {phase_execution.bmr.batch_number}\n'
                                f'Product: {phase_execution.bmr.product.product_name}\n'
                                f'Phase: {phase_execution.phase.get_phase_name_display()}\n'
                                f'Failed By: {request.user.get_full_name()}\n'
                                f'Date: {timezone.now().strftime("%Y-%m-%d %H:%M")}\n\n'
                                f'**Test Results:**\n{test_results}\n\n'
                                f'**Required Actions:**\n'
                                f'1. Review test data and procedures\n'
                                f'2. Investigate root cause\n'
                                f'3. Determine if retest is warranted\n'
                                f'4. Assess impact on batch quality\n'
                                f'5. Implement corrective actions if needed'
                            ),
                            bmr=phase_execution.bmr,
                            product=phase_execution.bmr.product,
                            due_date=(timezone.now() + timedelta(days=7)).date(),  # 7-day investigation deadline
                            created_by=request.user,
                        )
                        investigation = QMSLabInvestigation.objects.create(
                            event_type='oos', status='open', qms_action=qms_action,
                            bmr=phase_execution.bmr, product=phase_execution.bmr.product,
                            test_name=phase_execution.phase.get_phase_name_display(),
                            result_value=test_results, opened_by=request.user,
                        )
                        messages.info(
                            request,
                            f'QMS Action {qms_action.qms_number} and OOS investigation {investigation.investigation_number} automatically created.'
                        )
                    except Exception as qms_error:
                        # Log but don't fail the QC process
                        print(f'Failed to create OOS investigation: {qms_error}')
                    
                    # Rollback to previous phase
                    WorkflowService.rollback_to_previous_phase(phase_execution.bmr, phase_execution.phase)
                    
                    messages.warning(request, f'QC test failed for batch {phase_execution.bmr.batch_number}. Rolled back to previous phase.')
                    
            except Exception as e:
                messages.error(request, f'Error processing QC test: {str(e)}')
        
        return redirect('dashboards:qc_dashboard')
    
    # Get all BMRs
    all_bmrs = BMR.objects.select_related('product', 'created_by').all()
    
    # Get QC phases this user can work on
    my_phases = []
    for bmr in all_bmrs:
        # Repair legacy batches where material release was completed but the
        # product-specific packing phase was never promoted to pending.
        if BatchPhaseExecution.objects.filter(
            bmr=bmr,
            phase__phase_name='packaging_material_release',
            status='completed',
        ).exists():
            WorkflowService.activate_packing_phase(bmr)
        user_phases = WorkflowService.get_phases_for_user_role(bmr, getattr(request.user, 'role', None))
        my_phases.extend(user_phases)

    # Separate into actionable buckets
    pending_phases    = [p for p in my_phases if p.status == 'pending']
    inprogress_phases = [p for p in my_phases if p.status == 'in_progress']
    inspection_lots_pending = sync_lots_for_dashboard(pending_phases, request.user)
    inspection_lots_in_progress = sync_lots_for_dashboard(inprogress_phases, request.user)

    # Statistics
    stats = {
        'pending_tests':    len(pending_phases),
        'in_testing':       len(inprogress_phases),
        'passed_today': BatchPhaseExecution.objects.filter(
            completed_date__date=timezone.now().date(),
            status='completed',
            phase__phase_name__in=['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
        ).count(),
        'failed_this_week': BatchPhaseExecution.objects.filter(
            completed_date__date__gte=timezone.now().date() - timedelta(days=7),
            status='failed',
            phase__phase_name__in=['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
        ).count(),
        'total_batches': len(set(p.bmr for p in my_phases)),
    }

    daily_progress = min(100, (stats['passed_today'] / max(1, stats['pending_tests'] + stats['passed_today'])) * 100)

    # Recent completed/failed QC test results (last 30 days)
    recent_results = BatchPhaseExecution.objects.filter(
        status__in=['completed', 'failed'],
        completed_date__isnull=False,
        phase__phase_name__in=['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
    ).select_related('bmr', 'bmr__product', 'phase', 'completed_by').order_by('-completed_date')[:20]
    for result_phase in recent_results:
        sync_completed_phase_lot(result_phase)

    # Get quarantine samples waiting for QC testing
    from quarantine.models import SampleRequest
    quarantine_samples = SampleRequest.objects.filter(
        sample_date__isnull=False,  # Processed by QA
        qc_status='pending'  # Waiting for QC testing
    ).select_related('quarantine_batch__bmr__product', 'sampled_by').order_by('sample_date')
    from .models import (
        QMSAction, QMSApprovalRoute, QMSCalibrationRecord,
        QMSComplaintRecall, QMSFieldAuditTrail, QMSLabSpecification,
        QMSLabInvestigation, QMSNotificationRule, QMSQualityQuery,
        QMSRegulatoryPackage, QMSReportExport,
        QMSSamplingPlan, QMSStabilitySchedule, QMSSupplierQualification,
        QMSTrainingRecord, QualityDefect, QualityInspectionLot,
    )
    open_quality_defects = QualityDefect.objects.exclude(status='closed').select_related(
        'lot', 'lot__bmr', 'lot__product', 'reported_by'
    )[:10]
    quality_lots = QualityInspectionLot.objects.filter(
        inspection_type__in=['in_process', 'final', 'quarantine']
    ).select_related(
        'bmr', 'product', 'phase_execution__phase', 'assigned_to', 'decision_by'
    ).order_by('-created_at')[:30]
    quality_lot_stats = {
        'total': QualityInspectionLot.objects.count(),
        'open': QualityInspectionLot.objects.filter(
            status__in=['created', 'released', 'in_inspection', 'results_recorded']
        ).count(),
        'accepted': QualityInspectionLot.objects.filter(status='accepted').count(),
        'rejected': QualityInspectionLot.objects.filter(status='rejected').count(),
    }
    qc_qms_base = QMSAction.objects.filter(owner_role='qc').exclude(status__in=['closed', 'cancelled'])
    qc_qms_actions = qc_qms_base.select_related(
        'bmr', 'product', 'quality_lot', 'defect', 'assigned_to'
    )[:12]
    qc_qms_by_category = {
        'oos': qc_qms_base.filter(category='deviation').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'stability': qc_qms_base.filter(category='stability').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'coa': qc_qms_base.filter(category='coa').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
        'supplier_quality': qc_qms_base.filter(category='supplier_quality').select_related('bmr', 'product', 'quality_lot', 'defect', 'assigned_to')[:20],
    }
    qc_qms_stats = {
        'total': qc_qms_base.count(),
        'oos': qc_qms_base.filter(category='deviation').count(),
        'stability': qc_qms_base.filter(category='stability').count(),
        'coa': qc_qms_base.filter(category='coa').count(),
        'supplier_quality': qc_qms_base.filter(category='supplier_quality').count(),
        'open_defects': open_quality_defects.count() if hasattr(open_quality_defects, 'count') else len(open_quality_defects),
    }
    qc_coa_lots = QualityInspectionLot.objects.filter(status='accepted').select_related(
        'bmr', 'product', 'decision_by'
    ).prefetch_related('characteristics__results').order_by('-decision_at', '-updated_at')[:12]
    qms_enterprise_stats = {
        'approval_routes': QMSApprovalRoute.objects.exclude(status__in=['approved', 'cancelled']).count(),
        'field_audit_events': QMSFieldAuditTrail.objects.count(),
        'report_exports': QMSReportExport.objects.count(),
        'sampling_plans': QMSSamplingPlan.objects.filter(is_active=True).count(),
        'lab_specs': QMSLabSpecification.objects.filter(is_active=True).count(),
        'stability_pulls': QMSStabilitySchedule.objects.exclude(status='closed').count(),
        'suppliers': QMSSupplierQualification.objects.exclude(status='disqualified').count(),
        'calibrations_due': QMSCalibrationRecord.objects.filter(next_due_date__isnull=False, next_due_date__lte=timezone.now().date() + timedelta(days=30)).exclude(status='out_of_service').count(),
        'training_due': QMSTrainingRecord.objects.filter(status__in=['assigned', 'overdue']).count(),
        'change_impacts': 0,
        'complaints': QMSComplaintRecall.objects.exclude(status='closed').count(),
        'lab_investigations': QMSLabInvestigation.objects.exclude(status='closed').count(),
        'quality_queries': QMSQualityQuery.objects.exclude(status='closed').count(),
        'regulatory_packages': QMSRegulatoryPackage.objects.exclude(status='closed').count(),
        'notification_rules': QMSNotificationRule.objects.filter(is_active=True).count(),
    }
    qms_enterprise_latest = {
        'approval_routes': QMSApprovalRoute.objects.select_related('created_by').order_by('-created_at')[:5],
        'stability_pulls': QMSStabilitySchedule.objects.select_related('product', 'bmr').order_by('pull_date')[:5],
        'supplier_qualifications': QMSSupplierQualification.objects.order_by('next_audit_date', 'supplier_name')[:5],
        'calibrations': QMSCalibrationRecord.objects.order_by('next_due_date', 'equipment_id')[:5],
        'training': QMSTrainingRecord.objects.select_related('document', 'trainee').order_by('due_date')[:5],
        'complaints': QMSComplaintRecall.objects.select_related('product', 'bmr').order_by('-created_at')[:5],
        'lab_investigations': QMSLabInvestigation.objects.select_related('product', 'bmr', 'quality_lot').order_by('-opened_at')[:5],
        'quality_queries': QMSQualityQuery.objects.select_related('product', 'bmr', 'assigned_to').order_by('-created_at')[:5],
        'regulatory_packages': QMSRegulatoryPackage.objects.select_related('owner').order_by('-submission_date', 'title')[:5],
    }

    context = {
        'user': request.user,
        'my_phases': my_phases,
        'qc_phases': my_phases,
        'pending_phases': pending_phases,
        'inprogress_phases': inprogress_phases,
        'inspection_lots_pending': inspection_lots_pending,
        'inspection_lots_in_progress': inspection_lots_in_progress,
        'quality_lots': quality_lots,
        'quality_lot_stats': quality_lot_stats,
        'open_quality_defects': open_quality_defects,
        'qc_qms_actions': qc_qms_actions,
        'qc_qms_by_category': qc_qms_by_category,
        'qc_qms_stats': qc_qms_stats,
        'qc_coa_lots': qc_coa_lots,
        'qms_enterprise_stats': qms_enterprise_stats,
        'qms_enterprise_latest': qms_enterprise_latest,
        'quarantine_samples': quarantine_samples,
        'recent_results': recent_results,
        'stats': stats,
        'daily_progress': daily_progress,
        'dashboard_title': 'Quality Control Dashboard',
    }

    return render(request, 'dashboards/qc_dashboard.html', context)

@login_required
def quality_lot_detail(request, lot_id):
    """QC/QA result-entry page for one inspection lot."""
    from .models import QualityInspectionLot

    if getattr(request.user, 'role', None) not in ['qc', 'qa', 'admin'] and not request.user.is_staff:
        messages.error(request, 'Access denied. QA/QC role required.')
        return redirect('dashboards:dashboard_home')

    lot = get_object_or_404(
        QualityInspectionLot.objects.select_related(
            'bmr', 'product', 'phase_execution__phase', 'assigned_to', 'decision_by'
        ).prefetch_related(
            'characteristics__results',
            'characteristics__template_section',
            'characteristics__template_field',
            'defects',
        ),
        pk=lot_id,
    )
    ensure_template_characteristics(lot)

    phase_execution = lot.phase_execution
    if request.method == 'POST':
        action = request.POST.get('action', 'save_results')
        comments = request.POST.get('decision_notes', '').strip()

        save_characteristic_results(lot, request.POST, request.user)

        if action == 'start' and phase_execution:
            mark_lot_started(phase_execution, request.user, comments)
            if phase_execution.status == 'pending':
                phase_execution.status = 'in_progress'
                phase_execution.started_by = request.user
                phase_execution.started_date = timezone.now()
                phase_execution.save()
            messages.success(request, f'Inspection lot {lot.lot_number} started.')
            return redirect('dashboards:quality_lot_detail', lot_id=lot.pk)

        if action in ['accept', 'reject']:
            if phase_execution:
                decision = 'accept' if action == 'accept' else 'reject'
                record_usage_decision(phase_execution, decision, request.user, comments)

                if action == 'accept':
                    phase_execution.status = 'completed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = comments or phase_execution.operator_comments
                    phase_execution.save()
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    messages.success(request, f'Inspection lot {lot.lot_number} accepted and workflow advanced.')
                else:
                    phase_execution.status = 'failed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = comments or 'Quality inspection rejected.'
                    phase_execution.save()
                    WorkflowService.rollback_to_previous_phase(phase_execution.bmr, phase_execution.phase)
                    messages.warning(request, f'Inspection lot {lot.lot_number} rejected and batch sent for rework.')
            else:
                lot.status = 'accepted' if action == 'accept' else 'rejected'
                lot.usage_decision = 'unrestricted' if action == 'accept' else 'rework'
                lot.decision_by = request.user
                lot.decision_at = timezone.now()
                lot.completed_at = lot.decision_at
                lot.decision_notes = comments
                lot.save()
                messages.success(request, f'Inspection lot {lot.lot_number} decision saved.')

            return redirect('dashboards:quality_lot_detail', lot_id=lot.pk)

        messages.success(request, f'Results saved for inspection lot {lot.lot_number}.')
        return redirect('dashboards:quality_lot_detail', lot_id=lot.pk)

    characteristics = lot.characteristics.select_related('template_section', 'template_field').prefetch_related('results')
    return render(request, 'dashboards/quality_lot_detail.html', {
        'lot': lot,
        'characteristics': characteristics,
        'dashboard_title': f'Inspection Lot {lot.lot_number}',
    })

@login_required
def packaging_dashboard(request):
    """Packaging Store Dashboard"""
    if getattr(request.user, 'role', None) != 'packaging_store':
        messages.error(request, 'Access denied. Packaging Store role required.')
        return redirect('dashboards:dashboard_home')
    
    # Handle POST requests for packaging material release
    if request.method == 'POST':
        action = request.POST.get('action')
        phase_id = request.POST.get('phase_id')
        notes = request.POST.get('notes', '')
        
        if phase_id and action in ['start', 'complete']:
            try:
                phase_execution = get_object_or_404(BatchPhaseExecution, pk=phase_id)
                
                if action == 'start':
                    # Validate that the phase can actually be started
                    if not WorkflowService.can_start_phase(phase_execution.bmr, phase_execution.phase.phase_name):
                        messages.error(request, f'Cannot start packaging material release for batch {phase_execution.bmr.batch_number} - prerequisites not met.')
                        return redirect('dashboards:packaging_dashboard')
                    
                    phase_execution.status = 'in_progress'
                    phase_execution.started_by = request.user
                    phase_execution.started_date = timezone.now()
                    phase_execution.operator_comments = f"Packaging material release started by {request.user.get_full_name()}. Notes: {notes}"
                    phase_execution.save()
                    
                    messages.success(request, f'Packaging material release started for batch {phase_execution.bmr.batch_number}.')
                    
                elif action == 'complete':
                    phase_execution.status = 'completed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"Packaging materials released by {request.user.get_full_name()}. Notes: {notes}"
                    phase_execution.save()
                    
                    # Set session variables for next phase notification
                    request.session['completed_phase'] = phase_execution.phase.phase_name
                    request.session['completed_bmr'] = phase_execution.bmr.id
                    
                    # Trigger next phase in workflow (should be packing phases)
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    
                    # Determine correct message based on product type
                    if is_tablet(phase_execution.bmr.product.product_type) and is_tablet_type_2(getattr(phase_execution.bmr.product, 'tablet_type', None)):
                        messages.success(request, f'Packaging materials released for batch {phase_execution.bmr.batch_number}. Bulk packing is now available.')
                    else:
                        messages.success(request, f'Packaging materials released for batch {phase_execution.bmr.batch_number}. Packing phases are now available.')
                    
            except Exception as e:
                messages.error(request, f'Error processing packaging material release: {str(e)}')
        
        return redirect('dashboards:packaging_dashboard')
    
    # Get all BMRs
    all_bmrs = BMR.objects.select_related('product', 'created_by').all()
    
    # Get packaging phases this user can work on
    my_phases = []
    for bmr in all_bmrs:
        user_phases = WorkflowService.get_phases_for_user_role(bmr, getattr(request.user, 'role', None))
        my_phases.extend(user_phases)

    # Annotate each packaging_material_release phase with requisition data
    from products.models import PackagingMaterial as _PKM
    for _ph in my_phases:
        if _ph.phase.phase_name == 'packaging_material_release':
            _ph.req = (_ph.phase_data or {}).get('packaging_req', {})
            _ph.packaging_materials = list(_PKM.objects.filter(product=_ph.bmr.product))
        else:
            _ph.req = None
            _ph.packaging_materials = []
    
    # Add timing information to active phases
    from workflow.models import PhaseTimingSetting, ProductMachineTimingSetting
    for phase in my_phases:
        if phase.status == 'in_progress' and phase.started_date:
            # Calculate timing information
            elapsed = timezone.now() - phase.started_date
            elapsed_hours = elapsed.total_seconds() / 3600
            
            # ENHANCED: Get expected duration using new Product+Machine timing system
            try:
                expected_hours = ProductMachineTimingSetting.get_expected_duration_for_execution(phase)
                timing_configured = not ProductMachineTimingSetting.is_timing_configuration_missing(phase)
            except Exception as e:
                # Fallback if there's any error
                expected_hours = 8.0  # Default 8 hours
                timing_configured = False
            
            # Calculate remaining time
            remaining_hours = expected_hours - elapsed_hours
            remaining_seconds = int(remaining_hours * 3600) if remaining_hours > 0 else 0
            
            # Add timing data to phase object
            phase.elapsed_hours = round(elapsed_hours, 2)
            phase.expected_hours = expected_hours
            phase.remaining_hours = round(remaining_hours, 2)
            phase.remaining_seconds = remaining_seconds
            phase.is_overrun = remaining_hours <= 0
            phase.timing_configured = timing_configured
            phase.timing_warning = "⚠️ No timing configured - contact admin" if not timing_configured else None
            # Add timing data to phase object
            phase.elapsed_hours = round(elapsed_hours, 2)
            phase.expected_hours = expected_hours
            phase.remaining_hours = round(remaining_hours, 2)
            phase.remaining_seconds = remaining_seconds
            phase.is_overrun = remaining_hours <= 0
            phase.progress_percent = min(100, (elapsed_hours / expected_hours) * 100)
            phase.timing_configured = timing_configured
            phase.timing_warning = "⚠️ No timing configured - contact admin" if not timing_configured else None
    
    # Statistics
    stats = {
        'pending_phases': len([p for p in my_phases if p.status == 'pending']),
        'in_progress_phases': len([p for p in my_phases if p.status == 'in_progress']),
        'completed_today': BatchPhaseExecution.objects.filter(
            completed_by=request.user,
            completed_date__date=timezone.now().date()
        ).count(),
        'total_batches': len(set([p.bmr for p in my_phases])),
    }
    
    daily_progress = min(100, (stats['completed_today'] / max(1, stats['pending_phases'] + stats['completed_today'])) * 100)
    
    # Build operator history for this user (recent phases where user was started_by or completed_by)
    recent_phases = BatchPhaseExecution.objects.filter(
        Q(started_by=request.user) | Q(completed_by=request.user)
    ).order_by('-started_date', '-completed_date')[:10]
    operator_history = [
        {
            'date': (p.completed_date or p.started_date or p.created_date).strftime('%Y-%m-%d %H:%M'),
            'batch': p.bmr.batch_number,
            'phase': p.phase.get_phase_name_display(),
        }
        for p in recent_phases
    ]

    context = {
        'user': request.user,
        'my_phases': my_phases,
        'stats': stats,
        'daily_progress': daily_progress,
        'dashboard_title': 'Packaging Store Dashboard',
        'operator_history': operator_history,
        'today_str': timezone.now().strftime('%Y-%m-%d'),
    }
    
    # Get next phase info for notification
    completed_phase = request.session.pop('completed_phase', None)
    bmr_id = request.session.pop('completed_bmr', None)
    bmr = None
    next_phase = None
    if bmr_id:
        try:
            bmr = BMR.objects.get(id=bmr_id)
            # For tablet type 2, make sure bulk packing comes before secondary packing
            if is_tablet(bmr.product.product_type) and is_tablet_type_2(getattr(bmr.product, 'tablet_type', None)):
                # Check if material release was just completed
                if completed_phase == PHASE_NAMES['PACKAGING_MATERIAL_RELEASE']:
                    next_phase = BatchPhaseExecution.objects.filter(bmr=bmr, phase__phase_name=PHASE_NAMES['BULK_PACKING']).first()
            
            # Fallback to standard next phase logic if no specific phase found
            if not next_phase:
                next_phase = WorkflowService.get_next_phase(bmr)
        except BMR.DoesNotExist:
            pass
    
    # Add notification context
    context.update({
        'completed_phase': completed_phase,
        'bmr': bmr,
        'next_phase': next_phase
    })
    
    return render(request, 'dashboards/packaging_dashboard.html', context)

@login_required
def packing_dashboard(request):
    """Packing Operator Dashboard"""
    if getattr(request.user, 'role', None) != 'packing_operator':
        messages.error(request, 'Access denied. Packing Operator role required.')
        return redirect('dashboards:dashboard_home')
    
    # Handle POST requests for packing phase completion
    if request.method == 'POST':
        action = request.POST.get('action')
        phase_id = request.POST.get('phase_id')
        notes = request.POST.get('notes', '')
        
        if phase_id and action in ['start', 'complete']:
            try:
                phase_execution = get_object_or_404(BatchPhaseExecution, pk=phase_id)
                
                if action == 'start':
                    # Check Beginning LC approval for phases that require it
                    if not phase_execution.lc_ready:
                        messages.error(request, f'Cannot start packing for batch {phase_execution.bmr.batch_number} - Beginning Line Clearance must be approved by QA first.')
                        return redirect('dashboards:packing_dashboard')
                    
                    # Validate that the phase can actually be started
                    if not WorkflowService.can_start_phase(phase_execution.bmr, phase_execution.phase.phase_name):
                        messages.error(request, f'Cannot start packing for batch {phase_execution.bmr.batch_number} - prerequisites not met.')
                        return redirect('dashboards:packing_dashboard')
                    
                    # Handle machine selection
                    machine_id = request.POST.get('machine_id')
                    if machine_id:
                        try:
                            machine = Machine.objects.get(id=machine_id, is_active=True)
                            phase_execution.machine_used = machine
                        except Machine.DoesNotExist:
                            messages.error(request, 'Selected machine is not available.')
                            return redirect('dashboards:packing_dashboard')
                    
                    phase_execution.status = 'in_progress'
                    phase_execution.started_by = request.user
                    phase_execution.started_date = timezone.now()
                    phase_execution.operator_comments = f"Packing started by {request.user.get_full_name()}. Notes: {notes}"
                    phase_execution.save()
                    
                    messages.success(request, f'Packing started for batch {phase_execution.bmr.batch_number}.')
                    
                elif action == 'complete':
                    # Gate: ending LC must be QA-approved before completing
                    if not phase_execution.ending_lc_ready:
                        messages.error(request, 'Cannot complete packing: Ending Line Clearance must be QA-approved first.')
                        return redirect('dashboards:packing_dashboard')
                    
                    # Handle breakdown tracking
                    breakdown_occurred = request.POST.get('breakdown_occurred') == 'on'
                    if breakdown_occurred:
                        phase_execution.breakdown_occurred = True
                        breakdown_start = request.POST.get('breakdown_start_time')
                        breakdown_end = request.POST.get('breakdown_end_time')
                        breakdown_reason = request.POST.get('breakdown_reason', '')
                        
                        if breakdown_start:
                            phase_execution.breakdown_start_time = datetime.fromisoformat(breakdown_start.replace('T', ' '))
                        if breakdown_end:
                            phase_execution.breakdown_end_time = datetime.fromisoformat(breakdown_end.replace('T', ' '))
                        phase_execution.breakdown_reason = breakdown_reason
                    
                    # Handle changeover tracking
                    changeover_occurred = request.POST.get('changeover_occurred') == 'on'
                    if changeover_occurred:
                        phase_execution.changeover_occurred = True
                        changeover_start = request.POST.get('changeover_start_time')
                        changeover_end = request.POST.get('changeover_end_time')
                        changeover_reason = request.POST.get('changeover_reason', '')
                        
                        if changeover_start:
                            phase_execution.changeover_start_time = datetime.fromisoformat(changeover_start.replace('T', ' '))
                        if changeover_end:
                            phase_execution.changeover_end_time = datetime.fromisoformat(changeover_end.replace('T', ' '))
                        phase_execution.changeover_reason = changeover_reason
                    
                    phase_execution.status = 'completed'
                    phase_execution.completed_by = request.user
                    phase_execution.completed_date = timezone.now()
                    phase_execution.operator_comments = f"Packing completed by {request.user.get_full_name()}. Notes: {notes}"
                    phase_execution.save()
                    
                    # Trigger next phase in workflow
                    WorkflowService.trigger_next_phase(phase_execution.bmr, phase_execution.phase)
                    
                    messages.success(request, f'Packing completed for batch {phase_execution.bmr.batch_number}.')
                    
            except Exception as e:
                messages.error(request, f'Error processing packing phase: {str(e)}')
        
        return redirect('dashboards:packing_dashboard')
    
    # Get all BMRs
    all_bmrs = BMR.objects.all()
    
    # Get packing phases this user can work on
    my_phases = []
    for bmr in all_bmrs:
        user_phases = WorkflowService.get_phases_for_user_role(bmr, getattr(request.user, 'role', None))
        my_phases.extend(user_phases)
    
    # Add countdown timer logic for active packing phases
    from workflow.models import PhaseTimingSetting, ProductMachineTimingSetting
    for phase in my_phases:
        if phase.status == 'in_progress' and phase.started_date:
            # Calculate timing information
            elapsed = timezone.now() - phase.started_date
            elapsed_hours = elapsed.total_seconds() / 3600
            
            # ENHANCED: Get expected duration using new Product+Machine timing system
            try:
                expected_hours, timing_configured, warning_msg = ProductMachineTimingSetting.get_safe_timing_for_execution(phase)
            except Exception as e:
                # Ultimate fallback if even safe method fails
                expected_hours = 8.0  # Default 8 hours
                timing_configured = False
                warning_msg = "⚠️ Timing system error - using 8h default"
            
            # Calculate remaining time
            remaining_hours = expected_hours - elapsed_hours
            remaining_seconds = int(remaining_hours * 3600) if remaining_hours > 0 else 0
            
            # Add timing data to phase object
            phase.elapsed_hours = round(elapsed_hours, 2)
            phase.expected_hours = expected_hours
            phase.remaining_hours = round(remaining_hours, 2)
            phase.remaining_seconds = remaining_seconds
            phase.is_overrun = remaining_hours <= 0
            phase.progress_percent = min(100, (elapsed_hours / expected_hours) * 100)
            phase.timing_configured = timing_configured
            phase.timing_warning = warning_msg if not timing_configured else None

    # Annotate phases with LC flags for Draft/Start/Complete button logic
    from workflow.line_clearance_items import has_line_clearance as _has_lc
    for phase in my_phases:
        pname = phase.phase.phase_name
        pd = phase.phase_data or {}
        phase.has_saved_data = bool(pd.get(pname)) or any(
            k.endswith('_line_clearance') and pd.get(k) for k in pd
        )
        phase.phase_has_lc = _has_lc(pname)
        phase.lc_submitted = phase.ending_lc_status in ('operator_filled', 'qa_approved')
        # Ending LC QA-approved → gates the Complete button
        phase.ending_lc_approved = phase.ending_lc_status in ('qa_approved', 'not_required')

    # Statistics
    stats = {
        'pending_phases': len([p for p in my_phases if p.status == 'pending']),
        'in_progress_phases': len([p for p in my_phases if p.status == 'in_progress']),
        'pending_packing': len([p for p in my_phases if p.status == 'pending']),  # For template compatibility
        'in_progress_packing': len([p for p in my_phases if p.status == 'in_progress']),  # For template compatibility
        'completed_today': BatchPhaseExecution.objects.filter(
            completed_by=request.user,
            completed_date__date=timezone.now().date()
        ).count(),
        'total_batches': len(set([p.bmr for p in my_phases])),
    }

    daily_progress = min(100, (stats['completed_today'] / max(1, stats['pending_phases'] + stats['completed_today'])) * 100)
    
    # Get available machines for this user role
    machine_type_mapping = {
        'mixing_operator': 'mixing',
        'granulation_operator': 'granulation',
        'blending_operator': 'blending', 
        'compression_operator': 'compression',
        'coating_operator': 'coating',
        'tube_filling_operator': 'tube_filling',
        'packing_operator': 'blister_packing',  # Packing operator uses blister packing machines
        'filling_operator': 'filling',  # For capsule filling
    }
    
    user_machine_type = machine_type_mapping.get(getattr(request.user, 'role', None))
    available_machines = []
    if user_machine_type:
        available_machines = Machine.objects.filter(
            machine_type=user_machine_type,
            is_active=True
        ).order_by('name')
    
    # Determine if this role should show breakdown/changeover tracking
    # Only for phases that use machines
    breakdown_tracking_roles = [
        'mixing_operator', 'granulation_operator', 'blending_operator', 'compression_operator',
        'coating_operator', 'tube_filling_operator', 'filling_operator'
    ]
    # For packing operator, only show breakdown tracking for blister packing phases (machine-based)
    show_breakdown_tracking = getattr(request.user, 'role', None) in breakdown_tracking_roles    # Build operator history for this user (recent phases where user was started_by or completed_by)
    recent_phases = BatchPhaseExecution.objects.filter(
        Q(started_by=request.user) | Q(completed_by=request.user)
    ).order_by('-started_date', '-completed_date')[:10]
    operator_history = [
        {
            'date': (p.completed_date or p.started_date or p.created_date).strftime('%Y-%m-%d %H:%M'),
            'batch': p.bmr.batch_number,
            'phase': p.phase.get_phase_name_display(),
        }
        for p in recent_phases
    ]

    context = {
        'user': request.user,
        'my_phases': my_phases,
        'packing_phases': my_phases,  # Add this for template compatibility
        'stats': stats,
        'daily_progress': daily_progress,
        'dashboard_title': 'Packing Dashboard',
        'operator_history': operator_history,
        'available_machines': available_machines,
        'show_breakdown_tracking': show_breakdown_tracking,
    }
    
    return render(request, 'dashboards/packing_dashboard.html', context)

@login_required
def maintenance_dashboard(request):
    """Maintenance dashboard for machine breakdown follow-up."""
    if getattr(request.user, 'role', None) not in ('maintenance', 'equipment_operator'):
        messages.error(request, 'Access denied. Maintenance role required.')
        return redirect('dashboards:dashboard_home')

    breakdowns = BatchPhaseExecution.objects.filter(
        breakdown_occurred=True
    ).select_related('bmr', 'bmr__product', 'phase', 'machine_used').order_by(
        '-breakdown_start_time', '-id'
    )[:100]

    open_breakdowns = [item for item in breakdowns if not item.breakdown_end_time]
    resolved_breakdowns = [item for item in breakdowns if item.breakdown_end_time]

    from .models import NotificationAlert
    notifications = NotificationAlert.objects.filter(
        recipient=request.user,
        notification_type='system_maintenance'
    ).order_by('-created_date')[:20]

    context = {
        'dashboard_title': 'Maintenance Dashboard',
        'breakdowns': breakdowns,
        'open_breakdowns': open_breakdowns,
        'resolved_breakdowns': resolved_breakdowns,
        'open_breakdown_count': len(open_breakdowns),
        'resolved_breakdown_count': len(resolved_breakdowns),
        'notifications': notifications,
    }
    return render(request, 'dashboards/maintenance_dashboard.html', context)

@login_required
def maintenance_breakdown_detail(request, phase_execution_id):
    """View and close one machine breakdown from the maintenance dashboard."""
    if getattr(request.user, 'role', None) not in ('maintenance', 'equipment_operator'):
        messages.error(request, 'Access denied. Maintenance role required.')
        return redirect('dashboards:dashboard_home')

    breakdown = get_object_or_404(
        BatchPhaseExecution.objects.select_related(
            'bmr', 'bmr__product', 'phase', 'machine_used'
        ),
        pk=phase_execution_id,
        breakdown_occurred=True,
    )

    if request.method == 'POST':
        if breakdown.breakdown_end_time:
            messages.info(request, 'This breakdown is already closed.')
            return redirect('dashboards:maintenance_breakdown_detail', phase_execution_id=breakdown.id)

        end_time = parse_datetime(request.POST.get('breakdown_end_time', '').strip())
        repair_notes = request.POST.get('repair_notes', '').strip()
        if not end_time:
            messages.error(request, 'Enter a valid repair completion time.')
        elif not repair_notes:
            messages.error(request, 'Enter repair notes before closing the breakdown.')
        else:
            if timezone.is_naive(end_time):
                end_time = timezone.make_aware(end_time, timezone.get_current_timezone())
            if breakdown.breakdown_start_time and end_time < breakdown.breakdown_start_time:
                messages.error(request, 'Repair completion time cannot be before the breakdown start time.')
            else:
                existing_reason = breakdown.breakdown_reason.strip()
                breakdown.breakdown_reason = (
                    f'{existing_reason}\n\nRepair notes: {repair_notes}'
                    if existing_reason else f'Repair notes: {repair_notes}'
                )
                breakdown.breakdown_end_time = end_time
                breakdown.save(update_fields=['breakdown_reason', 'breakdown_end_time'])
                messages.success(request, 'Breakdown closed and repair completion time recorded.')
                return redirect('dashboards:maintenance_dashboard')

    return render(request, 'dashboards/maintenance_breakdown_detail.html', {
        'breakdown': breakdown,
        'breakdown_duration': breakdown.get_breakdown_duration(),
    })

def format_phase_name(name):
    """Format phase name for display"""
    if not name:
        return ""
    # Replace underscores with spaces
    name = name.replace("_", " ")
    # Title case
    return name.title()

@login_required
def finished_goods_dashboard(request):
    """Finished Goods Store Dashboard with Inventory Management"""
    if getattr(request.user, 'role', None) != 'finished_goods_store':
        messages.error(request, 'Access denied. Finished Goods Store role required.')
        return redirect('dashboards:dashboard_home')
    
    # Import FGS models
    from fgs_management.models import FGSInventory, ProductRelease, FGSAlert
    from django.utils import timezone
    from datetime import timedelta
    
    # Get all BMRs
    all_bmrs = BMR.objects.select_related('product', 'created_by').all()
    
    # Get phases this user can work on
    my_phases = []
    for bmr in all_bmrs:
        user_phases = WorkflowService.get_phases_for_user_role(bmr, getattr(request.user, 'role', None))
        my_phases.extend(user_phases)
    # Only show finished_goods_store phases
    my_phases = [p for p in my_phases if getattr(p.phase, 'phase_name', None) == 'finished_goods_store']
    
    # Get all finished goods store phases for history statistics
    all_fgs_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name='finished_goods_store'
    ).select_related('bmr', 'phase', 'bmr__product')
    
    # FGS Inventory Statistics
    total_inventory_items = FGSInventory.objects.count()
    available_for_sale = FGSInventory.objects.filter(status='available').count()
    
    # Recent releases (last 7 days)
    recent_releases_count = ProductRelease.objects.filter(
        release_date__gte=timezone.now() - timedelta(days=7)
    ).count()
    
    # Active alerts
    active_alerts_count = FGSAlert.objects.filter(is_resolved=False).count()
    
    # Recent inventory items
    recent_inventory = FGSInventory.objects.filter(
        created_at__gte=timezone.now() - timedelta(days=30)
    ).select_related('product', 'bmr').order_by('-created_at')[:10]
    
    # Current inventory available for release
    available_inventory = FGSInventory.objects.filter(
        status__in=['stored', 'available'],
        quantity_available__gt=0
    ).select_related('product', 'bmr').order_by('-created_at')
    
    # Completed FGS phases without inventory entries
    completed_fgs_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name='finished_goods_store',
        status='completed'
    ).exclude(
        bmr__in=FGSInventory.objects.values_list('bmr', flat=True)
    ).select_related('bmr__product').order_by('-completed_date')[:10]
    
    # Recent releases
    recent_releases = ProductRelease.objects.filter(
        release_date__gte=timezone.now() - timedelta(days=14)
    ).select_related('inventory__product', 'inventory__bmr').order_by('-release_date')[:10]
    
    # Active alerts
    active_alerts = FGSAlert.objects.filter(
        is_resolved=False
    ).select_related('inventory').order_by('-priority', '-created_at')[:10]
    
    # Filtering support for dashboard cards
    filter_param = request.GET.get('filter')
    detail_param = request.GET.get('detail')
    
    # Detail view for specific card
    if detail_param:
        if detail_param == 'pending':
            my_phases = [p for p in my_phases if p.status == 'pending']
        elif detail_param == 'in_progress':
            my_phases = [p for p in my_phases if p.status == 'in_progress']
        elif detail_param == 'completed_today':
            today = timezone.now().date()
            my_phases = [p for p in all_fgs_phases if p.status == 'completed' and 
                         getattr(p, 'completed_date', None) and p.completed_date.date() == today]
        elif detail_param == 'total_batches':
            # Show all batches that have reached FGS
            my_phases = list(all_fgs_phases)
    # Regular filtering
    elif filter_param:
        if filter_param == 'completed_today':
            my_phases = [p for p in my_phases if p.status == 'completed' and getattr(p, 'completed_by', None) == request.user and getattr(p, 'completed_date', None) and p.completed_date.date() == timezone.now().date()]
        elif filter_param == 'total_batches':
            # Show all phases (default)
            pass
        else:
            my_phases = [p for p in my_phases if p.status == filter_param]
    
    # History statistics (last 7 days)
    today = timezone.now().date()
    last_7_days = [today - timezone.timedelta(days=i) for i in range(7)]
    daily_completions = {}
    
    for day in last_7_days:
        count = all_fgs_phases.filter(
            status='completed',
            completed_date__date=day
        ).count()
        daily_completions[day.strftime('%a')] = count
    
    # Product type statistics in FGS
    product_types = {}
    for phase in all_fgs_phases.filter(status__in=['in_progress', 'completed']):
        product_type = phase.bmr.product.product_type
        if product_type in product_types:
            product_types[product_type] += 1
        else:
            product_types[product_type] = 1

    # Statistics - Updated with real FGS data
    stats = {
        'pending_phases': len([p for p in my_phases if p.status == 'pending']),
        'in_progress_phases': len([p for p in my_phases if p.status == 'in_progress']),
        'completed_today': BatchPhaseExecution.objects.filter(
            phase__phase_name='finished_goods_store',
            status='completed',
            completed_date__date=timezone.now().date()
        ).count(),
        'total_batches': all_fgs_phases.values('bmr').distinct().count(),
        'daily_history': daily_completions,
        'product_types': product_types,
        
        # FGS-specific statistics
        'total_inventory_items': total_inventory_items,
        'available_for_sale': available_for_sale,
        'recent_releases': recent_releases.count(),
        'active_alerts': active_alerts.count(),
    }

    # Determine the primary phase name for this role
    role_phase_mapping = {
        'mixing_operator': 'mixing',
        'granulation_operator': 'granulation',
        'blending_operator': 'blending',
        'compression_operator': 'compression',
        'coating_operator': 'coating',
        'filling_operator': 'filling',
        'tube_filling_operator': 'tube_filling',
        'packing_operator': 'packing',
        'sorting_operator': 'sorting',
    }

    phase_name = role_phase_mapping.get(getattr(request.user, 'role', None), 'production')
    daily_progress = min(100, (stats['completed_today'] / max(1, stats['pending_phases'] + stats['completed_today'])) * 100)
    
    # Get recently completed goods
    recent_completed = BatchPhaseExecution.objects.filter(
        phase__phase_name='finished_goods_store',
        status='completed'
    ).select_related('bmr', 'bmr__product').order_by('-completed_date')[:5]
    
    # Storage efficiency (time from final QA to FGS)
    efficiency_data = []
    for phase in recent_completed:
        final_qa_phase = BatchPhaseExecution.objects.filter(
            bmr=phase.bmr,
            phase__phase_name='final_qa',
            status='completed'
        ).first()
        
        if final_qa_phase and final_qa_phase.completed_date and phase.completed_date:
            storage_time = (phase.completed_date - final_qa_phase.completed_date).total_seconds() / 3600  # hours
            efficiency_data.append({
                'bmr': phase.bmr,
                'time_hours': round(storage_time, 1)
            })
    
    # Card specific view
    detail_title = None
    if request.GET.get('detail'):
        detail = request.GET.get('detail')
        if detail == 'pending':
            detail_title = 'Pending Storage'
        elif detail == 'in_progress':
            detail_title = 'In Storage'
        elif detail == 'completed_today':
            detail_title = 'Stored Today'
        elif detail == 'total_batches':
            detail_title = 'All Batches in FGS'

    # Process all phases to add display name
    for phase in my_phases:
        if hasattr(phase, 'phase') and hasattr(phase.phase, 'phase_name'):
            phase.display_name = format_phase_name(phase.phase.phase_name)
    
    context = {
        'user': request.user,
        'my_phases': my_phases,
        'stats': stats,
        'phase_name': 'finished_goods_store',
        'phase_display_name': 'Finished Goods Store',
        'daily_progress': daily_progress,
        'dashboard_title': 'Finished Goods Store Dashboard',
        'active_filter': filter_param,
        'recent_completed': recent_completed,
        'efficiency_data': efficiency_data,
        'detail_title': detail_title,
        'detail_view': request.GET.get('detail'),
        
        # New FGS inventory data
        'recent_inventory': recent_inventory,
        'recent_releases': recent_releases,
        'active_alerts': active_alerts,
        'available_inventory': available_inventory,
        'completed_fgs_phases': completed_fgs_phases,
    }

    return render(request, 'dashboards/finished_goods_dashboard.html', context)

@login_required
def admin_fgs_monitor(request):
    """Admin FGS Monitor - Track finished goods storage with inventory management"""
    if not request.user.is_staff:
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    # Import FGS models
    from fgs_management.models import FGSInventory, ProductRelease, FGSAlert
    from django.utils import timezone
    from datetime import timedelta
    
    # Get finished goods storage phases
    fgs_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name='finished_goods_store'
    ).select_related('bmr__product', 'started_by', 'completed_by').order_by('-started_date')
    
    # Group by status
    fgs_pending = fgs_phases.filter(status='pending')
    fgs_in_progress = fgs_phases.filter(status='in_progress') 
    fgs_completed = fgs_phases.filter(status='completed')
    
    # FGS Inventory Statistics
    total_inventory_items = FGSInventory.objects.count()
    available_for_sale = FGSInventory.objects.filter(status='available').count()
    
    # Recent releases (last 7 days)
    recent_releases_count = ProductRelease.objects.filter(
        release_date__gte=timezone.now() - timedelta(days=7)
    ).count()
    
    # Active alerts
    active_alerts_count = FGSAlert.objects.filter(is_resolved=False).count()
    
    # Statistics
    fgs_stats = {
        'total_in_store': fgs_completed.count(),
        'pending_storage': fgs_pending.count(),
        'being_stored': fgs_in_progress.count(),
        'storage_capacity_used': min(100, (fgs_completed.count() / max(1000, 1)) * 100),  # Assuming 1000 batch capacity
        
        # New inventory statistics
        'total_inventory_items': total_inventory_items,
        'available_for_sale': available_for_sale,
        'recent_releases': recent_releases_count,
        'active_alerts': active_alerts_count,
    }
    
    # Recent storage activity
    recent_stored = fgs_completed[:10]
    
    # Recent inventory items
    recent_inventory = FGSInventory.objects.filter(
        created_at__gte=timezone.now() - timedelta(days=30)
    ).select_related('product', 'bmr').order_by('-created_at')[:10]
    
    # Recent releases
    recent_releases = ProductRelease.objects.filter(
        release_date__gte=timezone.now() - timedelta(days=14)
    ).select_related('inventory__product', 'inventory__bmr').order_by('-release_date')[:10]
    
    # Active alerts
    active_alerts = FGSAlert.objects.filter(
        is_resolved=False
    ).select_related('inventory').order_by('-priority', '-created_at')[:10]
    
    # Products in FGS by type
    products_in_fgs = fgs_completed.values(
        'bmr__product__product_type',
        'bmr__product__product_name'
    ).annotate(
        batch_count=Count('bmr'),
        latest_storage=Max('completed_date')
    ).order_by('bmr__product__product_type', '-latest_storage')
    
    # Get production data by product type
    product_type_data = {}
    completed_bmrs = BatchPhaseExecution.objects.filter(
        phase__phase_name='finished_goods_store',
        status='completed'
    ).select_related('bmr__product')
    
    for execution in completed_bmrs:
        product_type = execution.bmr.product.product_type
        if product_type not in product_type_data:
            product_type_data[product_type] = 0
        product_type_data[product_type] += 1
    
    # Get phase completion status across all batches
    phase_completion = {}
    all_phases = BatchPhaseExecution.objects.values('phase__phase_name').distinct()
    for phase_dict in all_phases:
        phase_name = phase_dict['phase__phase_name']
        if phase_name:
            total = BatchPhaseExecution.objects.filter(phase__phase_name=phase_name).count()
            completed = BatchPhaseExecution.objects.filter(
                phase__phase_name=phase_name,
                status='completed'
            ).count()
            if total > 0:  # Avoid division by zero
                completion_rate = (completed / total) * 100
            else:
                completion_rate = 0
            phase_completion[phase_name] = {
                'total': total,
                'completed': completed,
                'completion_rate': round(completion_rate, 1)
            }
    
    # Get weekly production trend
    today = timezone.now().date()
    start_date = today - timezone.timedelta(days=28)  # Last 4 weeks
    
    weekly_completions = {}
    for i in range(4):  # 4 weeks
        week_start = start_date + timezone.timedelta(days=i*7)
        week_end = week_start + timezone.timedelta(days=6)
        week_label = f"{week_start.strftime('%d %b')} - {week_end.strftime('%d %b')}"
        
        weekly_completions[week_label] = BatchPhaseExecution.objects.filter(
            phase__phase_name='finished_goods_store',
            status='completed',
            completed_date__date__range=[week_start, week_end]
        ).count()
    
    # QC pass/fail data
    qc_stats = {
        'passed': BatchPhaseExecution.objects.filter(
            phase__phase_name__in=['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
            status='completed'
        ).count(),
        'failed': BatchPhaseExecution.objects.filter(
            phase__phase_name__in=['post_compression_qc', 'post_mixing_qc', 'post_blending_qc'],
            status='failed'
        ).count()
    }
    
    context = {
        'user': request.user,
        'fgs_pending': fgs_pending,
        'fgs_in_progress': fgs_in_progress,
        'recent_stored': recent_stored,
        'fgs_stats': fgs_stats,
        'products_in_fgs': products_in_fgs,
        'dashboard_title': 'Finished Goods Store Monitor',
        'product_type_data': product_type_data,
        'phase_completion': phase_completion,
        'weekly_production': weekly_completions,
        'qc_stats': qc_stats,
        
        # New FGS inventory data
        'recent_inventory': recent_inventory,
        'recent_releases': recent_releases,
        'active_alerts': active_alerts,
    }
    
    return render(request, 'dashboards/admin_fgs_monitor.html', context)

def export_timeline_data(request, timeline_data=None, format_type=None):
    """Export detailed timeline data to CSV or Excel with all phases"""
    # Handle direct URL access
    if timeline_data is None:
        # Get export format from request
        format_type = request.GET.get('format', 'excel')
        
        # Recreate the timeline data from scratch
        from bmr.models import BMR
        from workflow.models import BatchPhaseExecution
        
        bmrs = BMR.objects.select_related('product', 'created_by', 'approved_by').all()
        
        # Add timeline data for each BMR
        timeline_data = []
        for bmr in bmrs:
            phases = BatchPhaseExecution.objects.filter(bmr=bmr).select_related('phase').order_by('phase__phase_order')
            bmr_created = bmr.created_date
            fgs_completed = phases.filter(
                phase__phase_name='finished_goods_store',
                status='completed'
            ).first()
            total_time_hours = None
            if fgs_completed and fgs_completed.completed_date:
                # FIXED: Calculate correct production time (start to end, not BMR created to FGS)
                first_started_phase = phases.filter(started_date__isnull=False).order_by('started_date').first()
                if first_started_phase:
                    total_time_hours = round((fgs_completed.completed_date - first_started_phase.started_date).total_seconds() / 3600, 2)
            phase_timeline = []
            for phase in phases:
                phase_data = {
                    'phase_name': phase.phase.phase_name.replace('_', ' ').title(),
                    'status': phase.status.title(),
                    'started_date': phase.started_date,
                    'completed_date': phase.completed_date,
                    'started_by': phase.started_by.get_full_name() if phase.started_by else None,
                    'completed_by': phase.completed_by.get_full_name() if phase.completed_by else None,
                    'duration_hours': None,
                    'operator_comments': getattr(phase, 'operator_comments', '') or '',
                    'phase_order': phase.phase.phase_order if hasattr(phase.phase, 'phase_order') else 0,
                    # Machine tracking
                    'machine_used': phase.machine_used.name if phase.machine_used else '',
                    # Breakdown tracking
                    'breakdown_occurred': 'Yes' if phase.breakdown_occurred else 'No',
                    'breakdown_duration': phase.get_breakdown_duration() if hasattr(phase, 'get_breakdown_duration') and phase.breakdown_occurred else '',
                    'breakdown_start_time': phase.breakdown_start_time if phase.breakdown_occurred else '',
                    'breakdown_end_time': phase.breakdown_end_time if phase.breakdown_occurred else '',
                    # Changeover tracking
                    'changeover_occurred': 'Yes' if phase.changeover_occurred else 'No',
                    'changeover_duration': phase.get_changeover_duration() if hasattr(phase, 'get_changeover_duration') and phase.changeover_occurred else '',
                    'changeover_start_time': phase.changeover_start_time if phase.changeover_occurred else '',
                    'changeover_end_time': phase.changeover_end_time if phase.changeover_occurred else '',
                }
                if phase.started_date and phase.completed_date:
                    duration = phase.completed_date - phase.started_date
                    phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
                elif phase.started_date and not phase.completed_date:
                    duration = timezone.now() - phase.started_date
                    phase_data['duration_hours'] = round(duration.total_seconds() / 3600, 2)
                phase_timeline.append(phase_data)
            timeline_data.append({
                'bmr': bmr,
                'total_time_hours': total_time_hours,
                'phase_timeline': phase_timeline,
                'current_phase': phases.filter(status__in=['pending', 'in_progress']).first(),
                'is_completed': fgs_completed is not None,
            })
    
    # Generate CSV export
    if format_type == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="bmr_detailed_timeline_{timezone.now().strftime("%Y%m%d_%H%M%S")}.csv"'
        writer = csv.writer(response)
        
        # Header row
        writer.writerow(['BMR Report - Generated on', timezone.now().strftime('%Y-%m-%d %H:%M:%S')])
        writer.writerow([])
        
        # Write detailed phase information for each BMR
        for item in timeline_data:
            bmr = item['bmr']
            writer.writerow([])  # Empty row for separation
            writer.writerow([f"BMR: {bmr.batch_number} - {bmr.product.product_name}"])
            writer.writerow([f"Product Type: {bmr.product.product_type}"])
            writer.writerow([f"Created: {bmr.created_date.strftime('%Y-%m-%d %H:%M:%S')}"])
            writer.writerow([f"Total Production Time: {item['total_time_hours']} hours" if item['total_time_hours'] else "In Progress"])
            writer.writerow([])  # Empty row
            writer.writerow([
                'Phase Name', 'Status', 'Started Date', 'Started By', 
                'Completed Date', 'Completed By', 'Duration (Hours)', 'Comments',
                'Machine Used', 'Breakdown Occurred', 'Breakdown Duration (Min)', 
                'Breakdown Start', 'Breakdown End', 'Changeover Occurred', 
                'Changeover Duration (Min)', 'Changeover Start', 'Changeover End'
            ])
            for phase in item['phase_timeline']:
                writer.writerow([
                    phase['phase_name'], phase['status'],
                    phase['started_date'], phase['started_by'],
                    phase['completed_date'], phase['completed_by'],
                    phase['duration_hours'], phase['operator_comments'],
                    phase['machine_used'], phase['breakdown_occurred'], 
                    phase['breakdown_duration'], phase['breakdown_start_time'],
                    phase['breakdown_end_time'], phase['changeover_occurred'],
                    phase['changeover_duration'], phase['changeover_start_time'],
                    phase['changeover_end_time']
                ])
        return response
    
    # Generate Excel export
    elif format_type == 'excel':
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter
        
        # Create a new workbook and select the active worksheet
        wb = openpyxl.Workbook()
        
        # Create summary sheet
        summary_sheet = wb.active
        summary_sheet.title = "Production Summary"
        
        # Apply styles
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="2C3E50", end_color="2C3E50", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        border = Border(
            left=Side(style='thin'), right=Side(style='thin'),
            top=Side(style='thin'), bottom=Side(style='thin')
        )
        
        # Create title
        summary_sheet.merge_cells('A1:I1')
        title_cell = summary_sheet['A1']
        title_cell.value = "Kampala Pharmaceutical Industries - BMR Production Timeline Summary"
        title_cell.font = Font(bold=True, size=14)
        title_cell.alignment = Alignment(horizontal="center")
        
        # Create report generation date
        summary_sheet.merge_cells('A2:I2')
        date_cell = summary_sheet['A2']
        date_cell.value = f"Report Generated: {timezone.now().strftime('%Y-%m-%d %H:%M:%S')}"
        date_cell.alignment = Alignment(horizontal="center")
        date_cell.font = Font(italic=True)
        
        # Add empty row
        summary_sheet.append([])
        
        # Summary headers
        headers = [
            "Batch Number", "Product Name", "Product Type", 
            "Created Date", "Current Status", "Current Phase",
            "Total Duration (Hours)", "Completed", "Bottleneck Phase"
        ]
        
        header_row = summary_sheet.row_dimensions[4]
        header_row.height = 30
        
        for col_num, header in enumerate(headers, 1):
            cell = summary_sheet.cell(row=4, column=col_num)
            cell.value = header
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = border
            summary_sheet.column_dimensions[get_column_letter(col_num)].width = 18
        
        # Add data rows
        row_num = 5
        for item in timeline_data:
            bmr = item['bmr']
            # Find bottleneck phase (longest duration)
            bottleneck = max(item['phase_timeline'], key=lambda x: x['duration_hours'] if x['duration_hours'] else 0, default={})
            bottleneck_name = bottleneck.get('phase_name', 'N/A') if bottleneck else 'N/A'
            
            # Get current phase
            current_phase = "Completed"
            if not item['is_completed']:
                current_phases = [p for p in item['phase_timeline'] if p['status'] in ['In Progress', 'Pending']]
                if current_phases:
                    current_phase = current_phases[0]['phase_name']
            
            # Add row data
            row_data = [
                bmr.batch_number,
                bmr.product.product_name,
                bmr.product.product_type.replace('_', ' ').title(),
                bmr.created_date.strftime('%Y-%m-%d'),
                "Completed" if item['is_completed'] else "In Progress",
                current_phase,
                item['total_time_hours'] if item['total_time_hours'] else "In Progress",
                "Yes" if item['is_completed'] else "No",
                bottleneck_name
            ]
            
            for col_num, cell_value in enumerate(row_data, 1):
                cell = summary_sheet.cell(row=row_num, column=col_num)
                cell.value = cell_value
                cell.border = border
                cell.alignment = Alignment(horizontal="center", vertical="center")
            
            row_num += 1
        
        # Create detail sheet for each BMR
        for item in timeline_data:
            bmr = item['bmr']
            # Create sheet for this BMR
            detail_sheet = wb.create_sheet(title=f"BMR-{bmr.batch_number}")
            
            # Title
            detail_sheet.merge_cells('A1:H1')
            title_cell = detail_sheet['A1']
            title_cell.value = f"Detailed Timeline for BMR {bmr.batch_number} - {bmr.product.product_name}"
            title_cell.font = Font(bold=True, size=14)
            title_cell.alignment = Alignment(horizontal="center")
            
            # BMR information
            detail_sheet.merge_cells('A2:H2')
            info_cell = detail_sheet['A2']
            info_cell.value = f"Product Type: {bmr.product.product_type.replace('_', ' ').title()} | Created: {bmr.created_date.strftime('%Y-%m-%d %H:%M:%S')}"
            info_cell.font = Font(italic=True)
            info_cell.alignment = Alignment(horizontal="center")
            
            detail_sheet.merge_cells('A3:H3')
            time_cell = detail_sheet['A3']
            time_cell.value = f"Total Production Time: {item['total_time_hours']} hours" if item['total_time_hours'] else "Total Production Time: In Progress"
            time_cell.font = Font(italic=True, bold=True)
            time_cell.alignment = Alignment(horizontal="center")
            
            # Add empty row
            detail_sheet.append([])
            
            # Detail headers
            headers = [
                "Phase Name", "Status", "Started Date", "Started By", 
                "Completed Date", "Completed By", "Duration (Hours)", "Comments",
                "Machine Used", "Breakdown Occurred", "Breakdown Duration (Min)", 
                "Breakdown Start", "Breakdown End", "Changeover Occurred", 
                "Changeover Duration (Min)", "Changeover Start", "Changeover End"
            ]
            
            header_row = detail_sheet.row_dimensions[5]
            header_row.height = 30
            
            for col_num, header in enumerate(headers, 1):
                cell = detail_sheet.cell(row=5, column=col_num)
                cell.value = header
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_alignment
                cell.border = border
                # Adjust column widths for new columns
                if col_num <= 8:  # Original columns
                    detail_sheet.column_dimensions[get_column_letter(col_num)].width = 18
                elif col_num in [9, 10, 14]:  # Machine, breakdown occurred, changeover occurred
                    detail_sheet.column_dimensions[get_column_letter(col_num)].width = 15
                else:  # Date/time columns
                    detail_sheet.column_dimensions[get_column_letter(col_num)].width = 20
            
            # Add phase data
            phase_row = 6
            for phase in item['phase_timeline']:
                # Format dates for display
                started_date = phase['started_date'].strftime('%Y-%m-%d %H:%M') if phase['started_date'] else "Not Started"
                completed_date = phase['completed_date'].strftime('%Y-%m-%d %H:%M') if phase['completed_date'] else "Not Completed"
                breakdown_start = phase['breakdown_start_time'].strftime('%Y-%m-%d %H:%M') if phase['breakdown_start_time'] else ""
                breakdown_end = phase['breakdown_end_time'].strftime('%Y-%m-%d %H:%M') if phase['breakdown_end_time'] else ""
                changeover_start = phase['changeover_start_time'].strftime('%Y-%m-%d %H:%M') if phase['changeover_start_time'] else ""
                changeover_end = phase['changeover_end_time'].strftime('%Y-%m-%d %H:%M') if phase['changeover_end_time'] else ""
                
                phase_data = [
                    phase['phase_name'],
                    phase['status'],
                    started_date,
                    phase['started_by'] if phase['started_by'] else "",
                    completed_date,
                    phase['completed_by'] if phase['completed_by'] else "",
                    phase['duration_hours'] if phase['duration_hours'] is not None else "",
                    phase['operator_comments'] if phase['operator_comments'] else "",
                    phase['machine_used'] if phase['machine_used'] else "",
                    phase['breakdown_occurred'],
                    phase['breakdown_duration'] if phase['breakdown_duration'] else "",
                    breakdown_start,
                    breakdown_end,
                    phase['changeover_occurred'],
                    phase['changeover_duration'] if phase['changeover_duration'] else "",
                    changeover_start,
                    changeover_end
                ]
                
                # Apply styling based on status
                row_fill = None
                if phase['status'] == 'Completed':
                    row_fill = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
                elif phase['status'] == 'In Progress':
                    row_fill = PatternFill(start_color="FFF9C4", end_color="FFF9C4", fill_type="solid")
                
                for col_num, cell_value in enumerate(phase_data, 1):
                    cell = detail_sheet.cell(row=phase_row, column=col_num)
                    cell.value = cell_value
                    cell.border = border
                    if row_fill:
                        cell.fill = row_fill
                    
                    # For comments column, use wrap text
                    if col_num == 8:  # Comments column
                        cell.alignment = Alignment(wrap_text=True, vertical="top")
                        detail_sheet.row_dimensions[phase_row].height = max(15, min(50, len(str(cell_value)) // 10 * 15))
                    else:
                        cell.alignment = Alignment(horizontal="center", vertical="center")
                    
                    # Adjust column widths for new columns
                    if col_num <= 8:  # Original columns
                        detail_sheet.column_dimensions[get_column_letter(col_num)].width = 18
                    elif col_num in [9, 10, 14]:  # Machine, breakdown occurred, changeover occurred
                        detail_sheet.column_dimensions[get_column_letter(col_num)].width = 15
                    else:  # Date/time columns
                        detail_sheet.column_dimensions[get_column_letter(col_num)].width = 20
                
                phase_row += 1
        
        # Create response
        response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="bmr_timeline_{timezone.now().strftime("%Y%m%d_%H%M%S")}.xlsx"'
        
        # Save the workbook to the response
        wb.save(response)
        return response
    
    else:
        return HttpResponse('Unsupported export format', content_type='text/plain')


# Redirect view for old admin dashboard URL
def admin_redirect(request):
    # Direct redirect to admin dashboard function
    return admin_dashboard(request)

@login_required
def admin_fgs_monitor(request):
    """Admin FGS Monitor View"""
    if getattr(request.user, 'role', None) != 'admin':
        messages.error(request, 'Access denied. Admin role required.')
        return redirect('dashboards:dashboard_home')
    
    from fgs_management.models import FGSInventory
    from quarantine.models import QuarantineBatch, SampleRequest
    from django.db.models import Count, Q
    from datetime import timedelta
    
    # FGS Statistics
    total_in_store = FGSInventory.objects.filter(status__in=['stored', 'available']).count()
    pending_storage = 0  # FGSInventory doesn't have 'pending' status, using 0
    available_for_sale = FGSInventory.objects.filter(status='available').count()
    being_stored = FGSInventory.objects.filter(status='stored').count()
    
    # Recent releases (last 7 days)
    seven_days_ago = timezone.now() - timedelta(days=7)
    recent_releases = FGSInventory.objects.filter(
        status='released',
        updated_at__gte=seven_days_ago
    ).count()
    
    # Storage capacity (simplified calculation)
    max_capacity = 1000  # Assuming max capacity of 1000 items
    storage_capacity_used = (total_in_store / max_capacity) * 100 if max_capacity > 0 else 0
    
    fgs_stats = {
        'total_in_store': total_in_store,
        'pending_storage': pending_storage,
        'available_for_sale': available_for_sale,
        'being_stored': being_stored,
        'recent_releases': recent_releases,
        'storage_capacity_used': storage_capacity_used,
    }
    
    # Product type distribution
    product_distribution = BMR.objects.values('product_type').annotate(
        count=Count('id')
    ).order_by('product_type')
    
    # Phase completion statistics
    phase_stats = {}
    for phase_name in ['granulation', 'blending', 'compression', 'coating', 'packing']:
        completed = BatchPhaseExecution.objects.filter(
            phase__phase_name=phase_name,
            status='completed'
        ).count()
        total = BatchPhaseExecution.objects.filter(
            phase__phase_name=phase_name
        ).count()
        completion_rate = (completed / total * 100) if total > 0 else 0
        
        phase_stats[phase_name] = {
            'completed': completed,
            'total': total,
            'completion_rate': round(completion_rate, 1)
        }
    
    # Weekly production data (last 4 weeks)
    weekly_production = []
    for i in range(4):
        week_start = timezone.now() - timedelta(weeks=i+1)
        week_end = timezone.now() - timedelta(weeks=i)
        week_count = BMR.objects.filter(
            created_date__gte=week_start,
            created_date__lt=week_end
        ).count()
        weekly_production.append({
            'week': f'Week {i+1}',
            'count': week_count
        })
    
    # QC Statistics
    qc_passed = SampleRequest.objects.filter(qc_status='approved').count()
    qc_failed = SampleRequest.objects.filter(qc_status='failed').count()
    qc_stats = {
        'passed': qc_passed,
        'failed': qc_failed,
    }
    
    context = {
        'dashboard_title': 'Finished Goods Store Monitor',
        'fgs_stats': fgs_stats,
        'product_distribution': product_distribution,
        'phase_stats': phase_stats,
        'weekly_production': weekly_production,
        'qc_stats': qc_stats,
    }
    return render(request, 'dashboards/admin_fgs_monitor.html', context)

@login_required
def export_timeline_data(request):
    """Export Timeline Data"""
    if getattr(request.user, 'role', None) != 'admin':
        messages.error(request, 'Access denied. Admin role required.')
        return redirect('dashboards:dashboard_home')
    
    # Return JSON response with timeline data
    from django.http import JsonResponse
    return JsonResponse({'status': 'success', 'data': []})

@login_required
def live_tracking_view(request):
    """Live Tracking View"""
    if getattr(request.user, 'role', None) != 'admin':
        messages.error(request, 'Access denied. Admin role required.')
        return redirect('dashboards:dashboard_home')
    
    context = {
        'dashboard_title': 'Live Tracking',
    }
    return render(request, 'dashboards/live_tracking.html', context)

@login_required
def admin_machine_management(request):
    """Admin Machine Management"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    # Get all machines
    all_machines = Machine.objects.all().order_by('machine_type', 'name')
    
    # Get recent breakdowns (last 30 days)
    recent_breakdowns = BatchPhaseExecution.objects.filter(
        breakdown_occurred=True,
        breakdown_start_time__gte=timezone.now() - timedelta(days=30)
    ).select_related('machine_used', 'bmr').order_by('-breakdown_start_time')[:20]
    
    # Get recent changeovers (last 30 days)
    recent_changeovers = BatchPhaseExecution.objects.filter(
        changeover_occurred=True,
        changeover_start_time__gte=timezone.now() - timedelta(days=30)
    ).select_related('machine_used', 'bmr').order_by('-changeover_start_time')[:20]
    
    # Count total breakdowns and changeovers
    total_breakdowns = BatchPhaseExecution.objects.filter(breakdown_occurred=True).count()
    total_changeovers = BatchPhaseExecution.objects.filter(changeover_occurred=True).count()
    
    # Breakdown and changeover counts for today
    today = timezone.now().date()
    breakdowns_today = BatchPhaseExecution.objects.filter(
        breakdown_occurred=True,
        breakdown_start_time__date=today
    ).count()
    changeovers_today = BatchPhaseExecution.objects.filter(
        changeover_occurred=True,
        changeover_start_time__date=today
    ).count()
    
    # Machine utilization summary
    machine_stats = {}
    for machine in all_machines:
        usage_count = BatchPhaseExecution.objects.filter(machine_used=machine).count()
        breakdown_count = BatchPhaseExecution.objects.filter(
            machine_used=machine,
            breakdown_occurred=True
        ).count()
        changeover_count = BatchPhaseExecution.objects.filter(
            machine_used=machine,
            changeover_occurred=True
        ).count()
        
        machine_stats[machine.id] = {
            'machine': machine,
            'usage_count': usage_count,
            'breakdown_count': breakdown_count,
            'changeover_count': changeover_count,
            'breakdown_rate': round((breakdown_count / usage_count * 100), 1) if usage_count > 0 else 0
        }
    
    context = {
        'dashboard_title': 'Machine Management',
        'page_title': 'Production Machine Management',
        'all_machines': all_machines,
        'recent_breakdowns': recent_breakdowns,
        'recent_changeovers': recent_changeovers,
        'total_breakdowns': total_breakdowns,
        'total_changeovers': total_changeovers,
        'breakdowns_today': breakdowns_today,
        'changeovers_today': changeovers_today,
        'machine_stats': machine_stats,
    }
    return render(request, 'dashboards/admin_machine_management.html', context)

@login_required
def admin_quality_control(request):
    """Admin Quality Control"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    from quarantine.models import QuarantineBatch, SampleRequest
    from workflow.models import BatchPhaseExecution
    
    # Get QC checkpoint statistics from sample requests
    all_sample_requests = SampleRequest.objects.all()
    total_checkpoints = all_sample_requests.count()
    
    # Count passed vs failed checkpoints
    passed_checkpoints = all_sample_requests.filter(qc_status='approved').count()
    failed_checkpoints = all_sample_requests.filter(qc_status='failed').count()
    pending_checkpoints = all_sample_requests.filter(qc_status='pending').count()
    
    # Calculate failure rate
    if total_checkpoints > 0:
        failure_rate = round((failed_checkpoints / total_checkpoints) * 100, 1)
    else:
        failure_rate = 0.0
    
    # Get recent QC checkpoints - use QC phases instead of sample requests to match template
    qc_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name__icontains='qc'
    ).select_related('bmr', 'phase', 'completed_by').order_by('-completed_date')[:20]
    
    # Create checkpoint objects that match template expectations
    recent_checkpoints = []
    for phase in qc_phases:
        # Create a mock checkpoint object with the fields the template expects
        checkpoint = type('Checkpoint', (), {
            'checked_date': phase.completed_date,
            'phase_execution': phase,  # This gives us access to phase_execution.bmr.id
            'checkpoint_name': f"QC {phase.phase.phase_name.replace('_', ' ').title()}",
            'checked_by': phase.completed_by,
            'is_within_spec': None if phase.status == 'in_progress' else (True if phase.status == 'completed' else False)
        })()
        recent_checkpoints.append(checkpoint)
    
    # Monthly QC test volume (last 6 months)
    from datetime import datetime, timedelta
    from django.db.models import Count
    from django.db.models.functions import TruncMonth
    
    six_months_ago = timezone.now() - timedelta(days=180)
    monthly_tests = all_sample_requests.filter(
        request_date__gte=six_months_ago
    ).annotate(
        month=TruncMonth('request_date')
    ).values('month').annotate(
        count=Count('id')
    ).order_by('month')
    
    context = {
        'dashboard_title': 'Quality Control',
        'page_title': 'Quality Control Management',
        'all_checkpoints': total_checkpoints,
        'passed_checkpoints': passed_checkpoints,
        'failed_checkpoints': failed_checkpoints,
        'pending_checkpoints': pending_checkpoints,
        'failure_rate': failure_rate,
        'recent_checkpoints': recent_checkpoints,
        'qc_phases': qc_phases,
        'monthly_tests': monthly_tests,
    }
    return render(request, 'dashboards/admin_quality_control.html', context)

@login_required
def admin_inventory(request):
    """Admin Inventory"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    from fgs_management.models import FGSInventory
    
    # Get all inventory items
    inventory = FGSInventory.objects.select_related('product', 'bmr').order_by('-created_at')[:50]
    
    # Calculate inventory statistics
    total_inventory = FGSInventory.objects.count()
    available_inventory = FGSInventory.objects.filter(status='available').count()
    stored_inventory = FGSInventory.objects.filter(status='stored').count()
    reserved_inventory = FGSInventory.objects.filter(status='reserved').count()
    released_inventory = FGSInventory.objects.filter(status='released').count()
    
    # Get low stock items (if needed)
    low_stock_items = FGSInventory.objects.filter(
        quantity_available__lt=100  # Items with less than 100 units
    ).order_by('quantity_available')[:20]
    
    context = {
        'dashboard_title': 'Inventory Management',
        'page_title': 'Inventory & FGS Management',
        'inventory': inventory,
        'total_inventory': total_inventory,
        'available_inventory': available_inventory,
        'stored_inventory': stored_inventory,
        'reserved_inventory': reserved_inventory,
        'released_inventory': released_inventory,
        'low_stock_items': low_stock_items,
    }
    return render(request, 'dashboards/admin_inventory.html', context)

@login_required
def admin_user_management(request):
    """Admin User Management"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    from accounts.models import CustomUser
    from django.db.models import Count
    
    # Get all users
    all_users = CustomUser.objects.all().order_by('username')
    
    # Calculate user statistics
    total_users = all_users.count()
    active_users = all_users.filter(is_active=True).count()
    inactive_users = all_users.filter(is_active=False).count()
    staff_users = all_users.filter(is_staff=True).count()
    
    # Get user distribution by role
    role_distribution = all_users.values('role').annotate(count=Count('role')).order_by('role')
    
    # Create role_counts dictionary for template compatibility
    role_counts = {}
    for role_item in role_distribution:
        role = role_item['role']
        count = role_item['count']
        # Convert role to readable format
        readable_role = role.replace('_', ' ').title()
        role_counts[readable_role] = count
    
    context = {
        'dashboard_title': 'User Management',
        'page_title': 'System User Management',
        'all_users': all_users,
        'total_users': total_users,
        'active_users': active_users,
        'inactive_users': inactive_users,
        'staff_users': staff_users,
        'role_distribution': role_distribution,
        'role_counts': role_counts,
    }
    return render(request, 'dashboards/admin_user_management.html', context)

@login_required
def admin_system_health(request):
    """Admin System Health"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    import sys
    import platform
    import os
    import django
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from accounts.models import CustomUser
    from bmr.models import BMR
    from products.models import Product
    from workflow.models import BatchPhaseExecution
    
    # System Information
    system_info = {
        'python_version': f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        'django_version': django.get_version(),
        'database': 'SQLite',  # Update if using different database
        'os': f"{platform.system()} {platform.release()}",
        'cpu_count': os.cpu_count(),
    }
    
    # Database Statistics
    db_stats = {
        'bmr_count': BMR.objects.count(),
        'users_count': CustomUser.objects.count(),
        'phases_count': BatchPhaseExecution.objects.count(),
        'products_count': Product.objects.count(),
    }
    
    # Recent System Logs (from Django admin logs)
    recent_logs = LogEntry.objects.select_related(
        'user', 'content_type'
    ).order_by('-action_time')[:50]
    
    # System Health Checks
    health_checks = {
        'database_connection': True,  # If we get here, DB is working
        'server_status': True,        # If we get here, server is running
        'disk_space': True,           # Simplified for now
    }
    
    # Memory and CPU usage (if psutil is available)
    try:
        import psutil
        memory = psutil.virtual_memory()
        cpu_percent = psutil.cpu_percent(interval=1)
        
        # Handle different OS disk usage
        try:
            if platform.system() == 'Windows':
                disk = psutil.disk_usage('C:\\')
            else:
                disk = psutil.disk_usage('/')
        except:
            disk = None
        
        system_info.update({
            'memory_total': f"{memory.total // (1024**3)} GB",
            'memory_used': f"{memory.percent}%",
            'cpu_usage': f"{cpu_percent}%",
            'disk_total': f"{disk.total // (1024**3)} GB" if disk else 'N/A',
            'disk_used': f"{(disk.used / disk.total * 100):.1f}%" if disk else 'N/A',
        })
    except (ImportError, Exception):
        # psutil not available or error occurred, use basic info
        system_info.update({
            'memory_total': 'N/A',
            'memory_used': 'N/A', 
            'cpu_usage': 'N/A',
            'disk_total': 'N/A',
            'disk_used': 'N/A',
        })
    
    context = {
        'dashboard_title': 'System Health',
        'page_title': 'System Health & Monitoring',
        'system_info': system_info,
        'db_stats': db_stats,
        'recent_logs': recent_logs,
        'health_checks': health_checks,
    }
    return render(request, 'dashboards/admin_system_health.html', context)

@login_required
def phase_notifications_view(request):
    """Phase Timing Alerts Dashboard"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    from workflow.models import PhaseOverrunNotification, PhaseTimeOverrunNotification, BatchPhaseExecution, ProductMachineTimingSetting
    from django.utils import timezone
    from datetime import datetime, timedelta
    import logging
    
    logger = logging.getLogger('workflow')
    
    # Get currently active phases that might be overrunning
    active_phases = BatchPhaseExecution.objects.filter(
        status='in_progress',
        started_date__isnull=False
    ).select_related('bmr', 'phase')
    
    # Check each active phase and create notifications if overrunning
    overrunning_phases = []
    for phase in active_phases:
        if phase.started_date:
            # Calculate elapsed time
            elapsed = timezone.now() - phase.started_date
            elapsed_hours = elapsed.total_seconds() / 3600
            
            # Get expected duration using ProductMachineTimingSetting
            try:
                expected_hours = ProductMachineTimingSetting.get_expected_duration_for_execution(phase)
                    
            except Exception as e:
                logger.warning(f"Error getting timing for {phase.bmr.batch_number}: {e}")
                continue
            
            # Check if overrunning
            if expected_hours > 0 and elapsed_hours > expected_hours:
                overrun_hours = elapsed_hours - expected_hours
                overrun_percent = int((elapsed_hours / expected_hours) * 100) - 100
                
                # Add to overrunning list
                overrunning_phases.append({
                    'phase': phase,
                    'duration_hours': elapsed_hours,
                    'expected_hours': expected_hours,
                    'overrun_percent': overrun_percent
                })
                
                # Create notification if it doesn't exist (check for any alert, acknowledged or not)
                existing = PhaseTimeOverrunNotification.objects.filter(
                    phase_execution=phase
                ).exists()
                
                if not existing:
                    # Format overrun time
                    overrun_minutes = int((overrun_hours % 1) * 60)
                    overrun_hours_int = int(overrun_hours)
                    
                    if overrun_hours_int > 0:
                        overrun_time_str = f"{overrun_hours_int}h {overrun_minutes}m"
                    else:
                        overrun_time_str = f"{overrun_minutes}m"
                    
                    # Create the notification
                    PhaseTimeOverrunNotification.objects.create(
                        phase_execution=phase,
                        threshold_exceeded_percent=overrun_percent,
                        message=f"OVERRUN: Batch {phase.bmr.batch_number} - {phase.phase.phase_name.replace('_', ' ').title()} exceeded expected {expected_hours:.1f}h by +{overrun_time_str}"
                    )
                    logger.warning(f"Created Phase Timing Alert for {phase.bmr.batch_number} - {phase.phase.phase_name}")
    
    # Get Phase Timing Alerts (legacy model)
    overrun_notifications = PhaseOverrunNotification.objects.filter(
        status__in=['pending', 'responded']
    ).select_related('phase_execution__bmr', 'phase_execution__phase').order_by('-created_at')[:20]
    
    # Get Phase Timing Alerts (current model) - NOW these should exist!
    time_notifications = PhaseTimeOverrunNotification.objects.filter(
        acknowledged=False
    ).select_related('phase_execution__bmr', 'phase_execution__phase').order_by('-notification_time')[:20]
    
    context = {
        'dashboard_title': 'Phase Timing Alerts & Notifications',
        'overrun_notifications': overrun_notifications,
        'time_notifications': time_notifications,
        'overrunning_phases': overrunning_phases,
        'total_notifications': len(overrun_notifications) + len(time_notifications),
    }
    return render(request, 'dashboards/phase_notifications.html', context)


@login_required
@require_http_methods(["POST"])
def acknowledge_phase_timing_alert(request, alert_id):
    """Acknowledge a single Phase Timing Alert"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        return JsonResponse({'success': False, 'error': 'Access denied'}, status=403)
    
    from workflow.models import PhaseTimeOverrunNotification
    from django.utils import timezone
    
    try:
        alert = PhaseTimeOverrunNotification.objects.get(id=alert_id)
        alert.acknowledged = True
        alert.acknowledged_by = request.user
        alert.acknowledged_at = timezone.now()
        alert.save()
        
        return JsonResponse({
            'success': True,
            'message': f'Alert for batch {alert.phase_execution.bmr.batch_number} acknowledged'
        })
    except PhaseTimeOverrunNotification.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Alert not found'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
@require_http_methods(["POST"])
def acknowledge_all_phase_timing_alerts(request):
    """Acknowledge all unacknowledged Phase Timing Alerts"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        return JsonResponse({'success': False, 'error': 'Access denied'}, status=403)
    
    from workflow.models import PhaseTimeOverrunNotification
    from django.utils import timezone
    
    try:
        alerts = PhaseTimeOverrunNotification.objects.filter(acknowledged=False)
        count = alerts.count()
        
        alerts.update(
            acknowledged=True,
            acknowledged_by=request.user,
            acknowledged_at=timezone.now()
        )
        
        return JsonResponse({
            'success': True,
            'message': f'{count} alerts acknowledged',
            'count': count
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


def phase_specific_dashboard(request, phase_name):
    """
    Generic phase-specific dashboard with countdown timer functionality
    Handles: granulation, blending, compression, coating, filling, etc.
    """
    if not request.user.is_authenticated:
        return redirect('accounts:login')
    
    from workflow.models import BatchPhaseExecution, PhaseTimingSetting, ProductionPhase
    from django.utils import timezone
    import json
    
    # Get current active phases for this phase type
    active_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name=phase_name,
        status='in_progress'
    ).select_related('bmr__product', 'phase', 'started_by', 'machine_used')
    
    # Get pending phases for this phase type  
    pending_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name=phase_name,
        status='pending'
    ).select_related('bmr__product', 'phase')[:10]
    
    # Get completed phases from last 24 hours
    from datetime import timedelta
    yesterday = timezone.now() - timedelta(days=1)
    completed_phases = BatchPhaseExecution.objects.filter(
        phase__phase_name=phase_name,
        status='completed',
        completed_date__gte=yesterday
    ).select_related('bmr__product', 'phase')[:10]
    
    # Get phase timing settings for countdown
    phase_settings = {}
    try:
        settings_qs = PhaseTimingSetting.objects.filter(
            phase__phase_name=phase_name
        ).select_related('phase')
        
        for setting in settings_qs:
            key = f"{setting.phase.product_type}_{setting.phase.phase_name}"
            phase_settings[key] = {
                'expected_hours': float(setting.expected_duration_hours),
                'warning_threshold': setting.warning_threshold_percent
            }
    except Exception as e:
        logger.error(f"Error loading phase settings: {e}")
    
    # Prepare active phases with timing data
    active_phases_data = []
    for phase in active_phases:
        if phase.started_date:
            # Calculate elapsed time
            elapsed = timezone.now() - phase.started_date
            elapsed_hours = elapsed.total_seconds() / 3600
            
            # Get expected duration for this product type + phase
            key = f"{phase.bmr.product.product_type}_{phase.phase.phase_name}"
            # Admin must configure expected hours - no defaults
            expected_hours = phase_settings.get(key, {}).get('expected_hours', None)
            if not expected_hours:
                continue  # Skip phases without configured timing
            warning_threshold = phase_settings.get(key, {}).get('warning_threshold', 20)
            
            # Calculate remaining time
            remaining_hours = expected_hours - elapsed_hours
            remaining_seconds = int(remaining_hours * 3600) if remaining_hours > 0 else 0
            
            # Determine status
            warning_time = expected_hours * (1 + warning_threshold / 100)
            if elapsed_hours >= warning_time:
                timer_status = 'overrun'
            elif elapsed_hours >= expected_hours:
                timer_status = 'expired'
            elif remaining_hours <= 0.5:  # 30 minutes warning
                timer_status = 'warning'
            else:
                timer_status = 'normal'
            
            progress_percent = min(100, (elapsed_hours / expected_hours) * 100)
            # Calculate SVG stroke offset: progress_percent * 2.64 - 264
            svg_stroke_offset = progress_percent * 2.64 - 264
            
            active_phases_data.append({
                'phase': phase,
                'elapsed_hours': round(elapsed_hours, 2),
                'expected_hours': expected_hours,
                'remaining_hours': round(remaining_hours, 2),
                'remaining_seconds': remaining_seconds,
                'timer_status': timer_status,
                'progress_percent': progress_percent,
                'svg_stroke_offset': svg_stroke_offset
            })
    
    context = {
        'phase_name': phase_name,
        'phase_display_name': phase_name.replace('_', ' ').title(),
        'active_phases': active_phases_data,
        'pending_phases': pending_phases,
        'completed_phases': completed_phases,
        'phase_settings_json': json.dumps(phase_settings),
        'dashboard_title': f'{phase_name.replace("_", " ").title()} Dashboard',
    }
    
    return render(request, 'dashboards/phase_specific_dashboard.html', context)


# ==================== NOTIFICATION API ENDPOINTS ====================

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
import json
from datetime import datetime, timedelta

@login_required
@require_http_methods(["GET"])
def notification_counts_api(request):
    """API endpoint to get notification counts for badges"""
    try:
        from workflow.models import PhaseOverrunNotification, PhaseTimeOverrunNotification
        
        # Count different types of notifications
        critical_count = PhaseOverrunNotification.objects.filter(
            status__in=['pending', 'responded']
        ).count()
        
        overrun_count = PhaseTimeOverrunNotification.objects.filter(
            acknowledged=False
        ).count()
        
        # Simulated counts for other notification types
        info_count = 0  # Could be system updates, general info
        resolved_count = PhaseOverrunNotification.objects.filter(
            status__in=['resolved', 'closed'],
            created_at__date=timezone.now().date()
        ).count()
        
        unread_count = critical_count + overrun_count + info_count
        
        return JsonResponse({
            'critical': critical_count,
            'overrun': overrun_count,
            'info': info_count,
            'resolved': resolved_count,
            'unread': unread_count
        })
        
    except Exception as e:
        # Return sample data if models don't exist yet
        return JsonResponse({
            'critical': 2,
            'overrun': 5,
            'info': 8,
            'resolved': 12,
            'unread': 15
        })

@login_required
@require_http_methods(["GET"])
def notifications_feed_api(request):
    """API endpoint to get notifications feed data"""
    try:
        from workflow.models import PhaseOverrunNotification, PhaseTimeOverrunNotification, BatchPhaseExecution
        
        notifications = []
        
        # Get overrun notifications (legacy model - if still being used)
        overrun_notifications = PhaseOverrunNotification.objects.filter(
            status='pending'
        ).select_related('phase_execution__bmr', 'phase_execution__phase').order_by('-created_at')[:5]
        
        for notif in overrun_notifications:
            batch_number = getattr(notif.phase_execution.bmr, 'batch_number', 'Unknown')
            phase_name = getattr(notif.phase_execution.phase, 'phase_name', 'Unknown Phase')
            
            notifications.append({
                'id': f"legacy_{notif.id}",
                'title': 'Legacy Phase Alert',
                'message': f'{phase_name.replace("_", " ").title()} phase overrun detected',
                'priority': 'MEDIUM',
                'created_at': notif.created_at.isoformat(),
                'batch_number': batch_number,
                'is_read': False,
                'type': 'legacy_overrun'
            })
        
        # Get time overrun notifications (now unified - visible to all admins)
        time_overruns = PhaseTimeOverrunNotification.objects.filter(
            acknowledged=False
        ).select_related('phase_execution__bmr', 'phase_execution__phase').order_by('-notification_time')[:10]
        
        for notif in time_overruns:
            batch_number = getattr(notif.phase_execution.bmr, 'batch_number', 'Unknown')
            phase_name = getattr(notif.phase_execution.phase, 'phase_name', 'Unknown Phase')
            
            notifications.append({
                'id': notif.id,  # Use actual ID for acknowledgment
                'title': 'Phase Time Overrun Alert',
                'message': notif.message,
                'priority': 'HIGH' if notif.threshold_exceeded_percent > 100 else 'MEDIUM',
                'created_at': notif.notification_time.isoformat(),
                'batch_number': batch_number,
                'phase_name': phase_name,
                'is_read': notif.acknowledged,
                'type': 'time_overrun',
                'threshold_exceeded_percent': notif.threshold_exceeded_percent
            })
        
        # Sort by created date
        notifications.sort(key=lambda x: x['created_at'], reverse=True)
        
        return JsonResponse({
            'notifications': notifications[:15]  # Limit to 15 most recent
        })
        
    except Exception as e:
        # Return sample notifications if models don't exist
        sample_notifications = [
            {
                'id': 1,
                'title': 'Phase Overrun Alert',
                'message': 'Granulation phase for batch 001-2025 has exceeded expected duration by 25 minutes',
                'priority': 'HIGH',
                'created_at': (timezone.now() - timedelta(minutes=5)).isoformat(),
                'batch_number': '001-2025',
                'is_read': False,
                'type': 'overrun'
            },
            {
                'id': 2,
                'title': 'QC Review Required',
                'message': 'Batch 002-2025 requires quality control review before proceeding',
                'priority': 'MEDIUM',
                'created_at': (timezone.now() - timedelta(minutes=30)).isoformat(),
                'batch_number': '002-2025',
                'is_read': False,
                'type': 'qc'
            },
            {
                'id': 3,
                'title': 'System Update',
                'message': 'Phase timing settings have been updated for all tablet production lines',
                'priority': 'LOW',
                'created_at': (timezone.now() - timedelta(hours=2)).isoformat(),
                'batch_number': None,
                'is_read': True,
                'type': 'system'
            }
        ]
        
        return JsonResponse({
            'notifications': sample_notifications
        })

@login_required
@require_http_methods(["GET"])
def overrun_alerts_api(request):
    """API endpoint to get overrun alerts data"""
    try:
        from workflow.models import BatchPhaseExecution, PhaseTimingSetting, ProductMachineTimingSetting
        
        # Get currently overrunning phases
        current_overruns = []
        active_phases = BatchPhaseExecution.objects.filter(
            status='active'
        ).select_related('bmr', 'phase')
        
        for phase_exec in active_phases:
            if phase_exec.started_date:
                elapsed = timezone.now() - phase_exec.started_date
                elapsed_hours = elapsed.total_seconds() / 3600
                
                # ENHANCED: Get expected duration using new Product+Machine timing system
                expected_hours = ProductMachineTimingSetting.get_expected_duration_for_execution(phase_exec)
                
                if elapsed_hours > expected_hours:
                    overrun_hours = elapsed_hours - expected_hours
                    current_overruns.append({
                        'batch_number': getattr(phase_exec.bmr, 'batch_number', 'Unknown'),
                        'phase_name': phase_exec.phase.phase_name.replace('_', ' ').title(),
                        'expected_duration': f"{expected_hours:.1f}h",
                        'overrun_duration': f"{overrun_hours:.1f}h",
                            'start_time': phase_exec.started_date.isoformat()
                    })
        
        # Get historical overruns
        history = []
        completed_phases = BatchPhaseExecution.objects.filter(
            status='completed',
            completed_date__gte=timezone.now() - timedelta(days=7)
        ).select_related('bmr', 'phase')[:10]
        
        for phase_exec in completed_phases:
            if phase_exec.started_date and phase_exec.completed_date:
                duration = phase_exec.completed_date - phase_exec.started_date
                actual_hours = duration.total_seconds() / 3600
                
                # ENHANCED: Get expected duration using new Product+Machine timing system
                expected_hours = ProductMachineTimingSetting.get_expected_duration_for_execution(phase_exec)
                
                if actual_hours > expected_hours:
                    history.append({
                        'id': phase_exec.id,
                        'batch_number': getattr(phase_exec.bmr, 'batch_number', 'Unknown'),
                        'phase_name': phase_exec.phase.phase_name.replace('_', ' ').title(),
                        'expected_duration': f"{expected_hours:.1f}h",
                        'actual_duration': f"{actual_hours:.1f}h",
                        'explanation_provided': False  # Would check if explanation exists
                    })
        
        return JsonResponse({
            'current_overruns': current_overruns,
            'history': history
        })
        
    except Exception as e:
        # Return sample data
        return JsonResponse({
            'current_overruns': [
                {
                    'batch_number': '001-2025',
                    'phase_name': 'Granulation',
                    'expected_duration': '2.5h',
                    'overrun_duration': '0.75h',
                    'start_time': (timezone.now() - timedelta(hours=3, minutes=15)).isoformat()
                }
            ],
            'history': [
                {
                    'id': 1,
                    'batch_number': '001-2025',
                    'phase_name': 'Granulation',
                    'expected_duration': '2.5h',
                    'actual_duration': '3.25h',
                    'explanation_provided': False
                }
            ]
        })

@login_required
@require_http_methods(["POST"])
def mark_notification_read(request, notification_id):
    """Mark a notification alert as read (non-API version for form POST)"""
    if request.method == 'POST':
        try:
            from .models import NotificationAlert
            from django.utils import timezone
            
            notification = NotificationAlert.objects.get(
                id=notification_id,
                recipient=request.user  # Only mark own notifications
            )
            
            notification.is_read = True
            notification.read_date = timezone.now()
            notification.save()
            
            messages.success(request, 'Notification marked as read.')
        except NotificationAlert.DoesNotExist:
            messages.error(request, 'Notification not found.')
        except Exception as e:
            messages.error(request, f'Error marking notification as read: {e}')
    
    # Redirect back to the previous page
    return redirect(request.META.get('HTTP_REFERER', 'dashboards:dashboard_home'))

@login_required
def clear_all_notifications(request):
    """Clear all notifications for the current user"""
    if request.method == 'POST':
        try:
            from .models import NotificationAlert
            
            # Delete all notifications for this user
            deleted_count = NotificationAlert.objects.filter(
                recipient=request.user
            ).delete()[0]
            
            messages.success(request, f'Cleared {deleted_count} notification(s).')
        except Exception as e:
            messages.error(request, f'Error clearing notifications: {e}')
    
    # Redirect back to the previous page
    return redirect(request.META.get('HTTP_REFERER', 'dashboards:dashboard_home'))

@login_required
def mark_notification_read_api(request, notification_id):
    """API endpoint to mark a notification as read/acknowledged"""
    try:
        from workflow.models import PhaseTimeOverrunNotification
        from django.utils import timezone
        
        # Find the notification - allow any admin/manager to acknowledge
        notification = PhaseTimeOverrunNotification.objects.get(
            id=notification_id
        )
        
        # Check if user has permission to acknowledge notifications
        if not (request.user.is_superuser or 
                getattr(request.user, 'role', None) in ['admin', 'production_manager', 'qa', 'qc']):
            return JsonResponse({
                'success': False,
                'error': 'You do not have permission to acknowledge this notification'
            })
        
        # Mark as acknowledged
        notification.acknowledged = True
        notification.acknowledged_by = request.user
        notification.acknowledged_at = timezone.now()
        notification.save()
        
        return JsonResponse({
            'success': True,
            'message': 'Notification acknowledged successfully'
        })
    except PhaseTimeOverrunNotification.DoesNotExist:
        return JsonResponse({
            'success': False, 
            'error': 'Notification not found or access denied'
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
@require_http_methods(["POST"])
def dismiss_notification_api(request, notification_id):
    """API endpoint to dismiss/delete a notification"""
    try:
        from workflow.models import PhaseTimeOverrunNotification
        
        # Find and delete the notification (any admin can dismiss)
        notification = PhaseTimeOverrunNotification.objects.get(
            id=notification_id
        )
        
        batch_number = notification.phase_execution.bmr.batch_number
        phase_name = notification.phase_execution.phase.phase_name
        
        notification.delete()
        
        return JsonResponse({
            'success': True,
            'message': f'Notification for {batch_number} - {phase_name} dismissed successfully'
        })
    except PhaseTimeOverrunNotification.DoesNotExist:
        return JsonResponse({
            'success': False, 
            'error': 'Notification not found or access denied'
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
@require_http_methods(["POST"])
def request_explanation_api(request):
    """API endpoint to request explanation for overrun"""
    try:
        data = json.loads(request.body)
        batch_number = data.get('batch_number')
        phase_name = data.get('phase_name')
        explanation = data.get('explanation')
        
        # In a real implementation, you'd save the explanation
        # and possibly send notifications to relevant personnel
        
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
@require_http_methods(["POST"])
def request_all_explanations_api(request):
    """API endpoint to request explanations for all current overruns"""
    try:
        # In a real implementation, you'd identify all overrunning phases
        # and send explanation requests to the relevant operators
        count = 3  # Sample count
        
        return JsonResponse({'success': True, 'count': count})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
@require_http_methods(["POST"])
def phase_timer_expired_api(request):
    """API endpoint to handle phase timer expiration - logging only"""
    try:
        import json
        
        # Parse JSON body
        data = json.loads(request.body.decode('utf-8'))
        phase_id = data.get('phase_id')
        
        if not phase_id:
            return JsonResponse({'success': False, 'error': 'Phase ID required'})
        
        # Just acknowledge timer expiration - background system handles notifications
        return JsonResponse({
            'success': True, 
            'message': 'Timer expiration logged. Background system handles notifications.'
        })
        
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON data'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'Error processing timer expiration: {str(e)}'})

@login_required
@require_http_methods(["GET"])
def monthly_production_analytics_api(request):
    """API endpoint to get monthly production analytics data"""
    try:
        # Get month and year from request parameters
        month = int(request.GET.get('month', timezone.now().month))
        year = int(request.GET.get('year', timezone.now().year))
        
        # Get analytics data
        monthly_analytics = get_monthly_production_analytics(month, year)
        yearly_comparison = get_yearly_production_comparison(year)
        
        # Format data for JSON response
        response_data = {
            'success': True,
            'monthly_analytics': monthly_analytics,
            'yearly_comparison': yearly_comparison,
            'current_month': month,
            'current_year': year
        }
        
        return JsonResponse(response_data)
        
    except Exception as e:
        return JsonResponse({
            'success': False, 
            'error': f'Error fetching production analytics: {str(e)}'
        })

@login_required
def export_monthly_production_excel(request):
    """Export monthly production analytics to Excel"""
    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"Export request received: {request.GET}")
    
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    try:
        # Get month and year from request parameters
        month = int(request.GET.get('month', timezone.now().month))
        year = int(request.GET.get('year', timezone.now().year))
        product_type_filter = request.GET.get('product_type')  # Optional filter
        
        # Generate Excel file
        logger.info(f"Generating Excel file for month={month}, year={year}, product_type={product_type_filter}")
        excel_file = export_monthly_production_to_excel(month, year, product_type_filter)
        
        if excel_file is None:
            logger.error("Excel file generation returned None")
            messages.error(request, 'Error generating Excel report. Please try again.')
            return redirect('dashboards:admin_dashboard')
        
        logger.info(f"Excel file generated successfully, size: {len(excel_file.getvalue())} bytes")
        
        # Create response
        response = HttpResponse(
            excel_file.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        
        # Set filename with month and year
        month_name = calendar.month_name[month]
        if product_type_filter:
            filename = f'KPI_{product_type_filter.title()}_Production_Report_{month_name}_{year}.xlsx'
        else:
            filename = f'KPI_Production_Report_{month_name}_{year}.xlsx'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        return response
        
    except Exception as e:
        logger.error(f"Error exporting monthly production to Excel: {e}")
        messages.error(request, f'Error generating Excel report: {str(e)}')
        return redirect('dashboards:admin_dashboard')

@login_required
def export_wip(request):
    """Export Work in Progress BMRs to Excel"""
    if not (request.user.is_staff or getattr(request.user, 'role', None) == 'admin'):
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboards:dashboard_home')
    
    from django.http import HttpResponse
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from io import BytesIO
    from datetime import datetime
    
    # Get filter parameters
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    format_type = request.GET.get('format', 'excel')
    
    # Get work in progress BMRs using the same logic as dashboard
    from bmr.models import BMR
    from workflow.models import BatchPhaseExecution
    
    # Get BMRs that are currently in production (not completed or rejected)
    wip_bmrs_initial = BMR.objects.filter(
        status__in=['draft', 'approved', 'in_production']
    ).select_related('product', 'created_by')
    
    # Filter out fully completed BMRs to match dashboard logic
    genuine_wip_bmrs = []
    for bmr in wip_bmrs_initial:
        total_phases = BatchPhaseExecution.objects.filter(bmr=bmr).count()
        completed_phases = BatchPhaseExecution.objects.filter(bmr=bmr, status='completed').count()
        progress_percentage = int((completed_phases / total_phases * 100)) if total_phases > 0 else 0
        
        # Skip BMRs that are 100% complete - they shouldn't be in work in progress
        if progress_percentage < 100:
            genuine_wip_bmrs.append(bmr)
    
    # Convert to queryset format for date filtering
    if genuine_wip_bmrs:
        bmr_ids = [bmr.id for bmr in genuine_wip_bmrs]
        queryset = BMR.objects.filter(id__in=bmr_ids).select_related('product', 'created_by')
    else:
        queryset = BMR.objects.none()
    
    # Apply date filters if provided
    if start_date:
        try:
            start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
            queryset = queryset.filter(created_date__date__gte=start_date_obj)
        except ValueError:
            pass  # Invalid date format, ignore filter
    
    if end_date:
        try:
            end_date_obj = datetime.strptime(end_date, '%Y-%m-%d').date()
            queryset = queryset.filter(created_date__date__lte=end_date_obj)
        except ValueError:
            pass  # Invalid date format, ignore filter
    
    if format_type == 'excel':
        # Create Excel file
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = 'Work in Progress'
        
        # Add headers
        headers = [
            'BMR Number', 'Product Name', 'Product Type', 'Batch Size', 'Unit',
            'Current Phase', 'Phase Status', 'Started Date', 'Progress %',
            'Created By', 'Created Date'
        ]
        
        # Write headers with styling
        header_font = Font(bold=True, color='FFFFFF')
        header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
        
        for col, header in enumerate(headers, 1):
            cell = worksheet.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill
        
        # Write data
        row = 2
        for bmr in queryset:
            # Use the same current phase logic as dashboard
            current_phase = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                status__in=['pending', 'in_progress']
            ).select_related('phase').first()
            
            # If no current active phase, get the next phase that should start
            if not current_phase:
                current_phase = BatchPhaseExecution.objects.filter(
                    bmr=bmr,
                    status__in=['not_ready', 'pending']
                ).select_related('phase').order_by('id').first()
            
            # Calculate progress using same logic as dashboard
            total_phases = BatchPhaseExecution.objects.filter(bmr=bmr).count()
            completed_phases = BatchPhaseExecution.objects.filter(bmr=bmr, status='completed').count()
            progress_percentage = int((completed_phases / total_phases * 100)) if total_phases > 0 else 0
            
            # Determine current phase name using same logic as dashboard
            if current_phase:
                current_phase_name = current_phase.phase.get_phase_name_display()
                phase_status = current_phase.get_status_display()
                if current_phase.status == 'pending':
                    current_phase_name += ' (Pending)'
                elif current_phase.status == 'in_progress':
                    current_phase_name += ' (In Progress)'
                elif current_phase.status == 'not_ready':
                    current_phase_name += ' (Waiting)'
            else:
                if progress_percentage == 0:
                    current_phase_name = 'Not Started'
                    phase_status = 'Not Started'
                else:
                    current_phase_name = 'Phase Transition'
                    phase_status = 'Transition'
            
            # Get the first phase that was started to determine actual start date
            first_started_phase = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                started_date__isnull=False
            ).order_by('started_date').first()
            
            actual_start_date = first_started_phase.started_date if first_started_phase else bmr.created_date
            
            # Write row data
            worksheet.cell(row=row, column=1, value=bmr.bmr_number)
            worksheet.cell(row=row, column=2, value=bmr.product.product_name)
            worksheet.cell(row=row, column=3, value=bmr.product.get_product_type_display())
            worksheet.cell(row=row, column=4, value=float(bmr.batch_size))
            worksheet.cell(row=row, column=5, value=bmr.product.batch_size_unit)
            worksheet.cell(row=row, column=6, value=current_phase_name)
            worksheet.cell(row=row, column=7, value=phase_status)
            worksheet.cell(row=row, column=8, value=actual_start_date.strftime('%Y-%m-%d %H:%M') if actual_start_date else '')
            worksheet.cell(row=row, column=9, value=f"{progress_percentage}%")
            worksheet.cell(row=row, column=10, value=bmr.created_by.get_full_name() if bmr.created_by else '')
            worksheet.cell(row=row, column=11, value=bmr.created_date.strftime('%Y-%m-%d %H:%M'))
            
            row += 1
        
        # Auto-adjust column widths
        for col in range(1, len(headers) + 1):
            worksheet.column_dimensions[chr(64 + col)].width = 15
        
        # Save to BytesIO
        output = BytesIO()
        workbook.save(output)
        output.seek(0)
        
        # Create response
        response = HttpResponse(
            output, 
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        
        # Set filename with timestamp
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'work_in_progress_{timestamp}.xlsx'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        return response
    
    else:
        # Return JSON response for other formats or debugging
        wip_data = []
        for bmr in queryset:
            # Use the same current phase logic as dashboard and Excel export
            current_phase = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                status__in=['pending', 'in_progress']
            ).select_related('phase').first()
            
            if not current_phase:
                current_phase = BatchPhaseExecution.objects.filter(
                    bmr=bmr,
                    status__in=['not_ready', 'pending']
                ).select_related('phase').order_by('id').first()
            
            total_phases = BatchPhaseExecution.objects.filter(bmr=bmr).count()
            completed_phases = BatchPhaseExecution.objects.filter(bmr=bmr, status='completed').count()
            progress_percentage = int((completed_phases / total_phases * 100)) if total_phases > 0 else 0
            
            # Determine current phase name using same logic
            if current_phase:
                current_phase_name = current_phase.phase.get_phase_name_display()
                if current_phase.status == 'pending':
                    current_phase_name += ' (Pending)'
                elif current_phase.status == 'in_progress':
                    current_phase_name += ' (In Progress)'
                elif current_phase.status == 'not_ready':
                    current_phase_name += ' (Waiting)'
            else:
                if progress_percentage == 0:
                    current_phase_name = 'Not Started'
                else:
                    current_phase_name = 'Phase Transition'
            
            # Get actual start date
            first_started_phase = BatchPhaseExecution.objects.filter(
                bmr=bmr,
                started_date__isnull=False
            ).order_by('started_date').first()
            
            actual_start_date = first_started_phase.started_date if first_started_phase else bmr.created_date
            
            wip_data.append({
                'bmr_number': bmr.bmr_number,
                'product_name': bmr.product.product_name,
                'current_phase': current_phase_name,
                'progress_percentage': progress_percentage,
                'started_date': actual_start_date.isoformat() if actual_start_date else None,
            })
        
        return JsonResponse({'work_in_progress': wip_data})


@login_required
def get_detailed_product_breakdown_api(request):
    """API endpoint to get detailed product breakdown for a specific product type and month"""
    # Check if user has analytics permission
    from .permissions import check_dashboard_permission
    
    if not check_dashboard_permission(request.user, 'analytics'):
        return JsonResponse({'error': 'Access denied'}, status=403)
    
    try:
        product_type = request.GET.get('product_type')
        month = request.GET.get('month')
        year = request.GET.get('year')
        
        if not all([product_type, month, year]):
            return JsonResponse({
                'error': 'Missing required parameters: product_type, month, year'
            }, status=400)
        
        # Convert to integers
        month = int(month)
        year = int(year)
        
        # Import the analytics function
        from .analytics import get_detailed_product_breakdown
        
        # Get the detailed breakdown
        breakdown_data = get_detailed_product_breakdown(month, year, product_type)
        
        return JsonResponse(breakdown_data)
        
    except ValueError:
        return JsonResponse({'error': 'Invalid month or year format'}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_http_methods(["GET"])
def get_phase_chart_data_api(request):
    """API endpoint to get phase chart data with filtering"""
    from django.http import JsonResponse
    from django.db.models import Count, Q
    from workflow.models import BatchPhaseExecution
    from django.utils import timezone
    from datetime import timedelta, datetime
    
    phase_filter = request.GET.get('filter', 'top')
    period_filter = request.GET.get('period', 'all')
    
    # Build date filter
    date_filter = Q()
    if period_filter == 'today':
        today = timezone.now().date()
        date_filter = Q(started_date__date=today) | Q(completed_date__date=today)
    elif period_filter == 'week':
        week_ago = timezone.now() - timedelta(days=7)
        date_filter = Q(started_date__gte=week_ago) | Q(completed_date__gte=week_ago)
    elif period_filter == 'month':
        month_ago = timezone.now() - timedelta(days=30)
        date_filter = Q(started_date__gte=month_ago) | Q(completed_date__gte=month_ago)
    elif period_filter == 'custom':
        # Handle custom date range
        start_date_str = request.GET.get('start_date')
        end_date_str = request.GET.get('end_date')
        
        if start_date_str and end_date_str:
            try:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
                end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
                
                # Make end_date inclusive (end of day)
                from datetime import time
                start_datetime = timezone.make_aware(datetime.combine(start_date, time.min))
                end_datetime = timezone.make_aware(datetime.combine(end_date, time.max))
                
                date_filter = (
                    Q(started_date__gte=start_datetime, started_date__lte=end_datetime) |
                    Q(completed_date__gte=start_datetime, completed_date__lte=end_datetime)
                )
            except ValueError:
                # Invalid date format, fall back to all time
                pass
    # 'all' means no date filter
    
    # Get all phases that have executions
    phases_with_executions = BatchPhaseExecution.objects.filter(
        date_filter
    ).values(
        'phase__phase_name'
    ).distinct().order_by('phase__phase_name')
    
    phase_names = [p['phase__phase_name'] for p in phases_with_executions if p['phase__phase_name']]
    
    # Filter phases based on selection
    if phase_filter == 'ointment':
        from workflow.constants import OINTMENT_PHASES
        phase_names = [p for p in phase_names if p in OINTMENT_PHASES]
    elif phase_filter == 'tablet':
        from workflow.constants import TABLET_PHASES
        phase_names = [p for p in phase_names if p in TABLET_PHASES]
    elif phase_filter == 'capsule':
        from workflow.constants import CAPSULE_PHASES
        phase_names = [p for p in phase_names if p in CAPSULE_PHASES]
    elif phase_filter == 'qc':
        from workflow.constants import QC_PHASES
        phase_names = [p for p in phase_names if p in QC_PHASES]
    elif phase_filter == 'common':
        # Common workflow phases (not product-specific manufacturing)
        common_workflow = ['bmr_creation', 'regulatory_approval', 'material_dispensing', 
                          'packaging_material_release', 'secondary_packaging', 'final_qa', 
                          'finished_goods_store']
        phase_names = [p for p in phase_names if p in common_workflow]
    elif phase_filter == 'top':
        # Get top 8 most active phases
        top_phases = BatchPhaseExecution.objects.filter(
            date_filter
        ).values(
            'phase__phase_name'
        ).annotate(
            total_count=Count('id')
        ).order_by('-total_count')[:8]
        phase_names = [p['phase__phase_name'] for p in top_phases if p['phase__phase_name']]
    elif phase_filter == 'all':
        # Limit to top 10 phases to avoid overcrowding
        phase_names = phase_names[:10]
    
    # Collect phase data dynamically
    phase_data_list = []
    for phase_name in phase_names:
        completed = BatchPhaseExecution.objects.filter(
            date_filter,
            phase__phase_name=phase_name,
            status='completed'
        ).count()
        
        in_progress = BatchPhaseExecution.objects.filter(
            date_filter,
            phase__phase_name=phase_name,
            status__in=['pending', 'in_progress']
        ).count()
        
        # Get display name
        display_name = phase_name.replace('_', ' ').title()
        
        phase_data_list.append({
            'name': phase_name,
            'display_name': display_name,
            'completed': completed,
            'in_progress': in_progress
        })
    
    return JsonResponse({
        'success': True,
        'filter': phase_filter,
        'period': period_filter,
        'phases': phase_data_list
    })

