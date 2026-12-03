from django.test import SimpleTestCase

from .views import _sanitize_pdf_html


class PDFExportSanitizationTests(SimpleTestCase):
    def test_form_controls_are_converted_to_saved_values(self):
        html = '''
            <script>alert("not for PDF")</script>
            <input type="text" value="Batch 001">
            <textarea>Operator comment</textarea>
            <select><option>Wrong</option><option selected>Approved</option></select>
            <input type="checkbox" checked>
        '''

        result = _sanitize_pdf_html(html)

        self.assertNotIn('<script', result.lower())
        self.assertNotIn('<input', result.lower())
        self.assertNotIn('<textarea', result.lower())
        self.assertNotIn('<select', result.lower())
        self.assertIn('Batch 001', result)
        self.assertIn('Operator comment', result)
        self.assertIn('Approved', result)
        self.assertIn('[x]', result)

    def test_empty_controls_remain_visible_as_empty_cells(self):
        result = _sanitize_pdf_html('<input type="text" value="">')

        self.assertIn('pdf-form-value', result)
        self.assertIn('&nbsp;', result)
