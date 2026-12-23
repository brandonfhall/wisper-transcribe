// Send only the lines that were changed, so a page left open doesn't put back
// names that were changed somewhere else in the meantime.
document.getElementById('edit-form').addEventListener('formdata', function(e) {
  e.target.querySelectorAll('input[name^="speaker_"]').forEach(function(input) {
    if (input.value === input.defaultValue) e.formData.delete(input.name);
  });
});
