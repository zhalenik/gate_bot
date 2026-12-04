'use strict';
window.gatebotPasswordFields = function (password, confirmation) {
  const rules = [
    ['От 8 до 1024 символов', value => [...value].length >= 8 && [...value].length <= 1024],
    ['Строчная буква', value => /\p{Lowercase}/u.test(value)],
    ['Заглавная буква', value => /\p{Uppercase}/u.test(value)],
    ['Цифра', value => /\p{Nd}/u.test(value)],
    ['Специальный символ', value => /[^\p{L}\p{N}\s]/u.test(value)],
  ];
  const list = document.createElement('ul');
  list.className = 'password-requirements';
  password.closest('.form-group').append(list);
  const items = rules.map(() => list.appendChild(document.createElement('li')));
  const check = () => {
    let valid = true;
    rules.forEach(([label, matches], index) => {
      const ok = matches(password.value);
      items[index].textContent = (ok ? '✓ ' : '○ ') + label;
      items[index].classList.toggle('valid', ok);
      valid = valid && ok;
    });
    password.setCustomValidity(valid ? '' : 'Выполните требования к паролю.');
    confirmation.setCustomValidity(confirmation.value === password.value ? '' : 'Пароли не совпадают.');
  };
  password.minLength = confirmation.minLength = 8;
  password.maxLength = confirmation.maxLength = 1024;
  password.addEventListener('input', check);
  confirmation.addEventListener('input', check);
  check();
};
for (const form of document.forms) {
  const fields = form.querySelectorAll('input[autocomplete="new-password"]');
  if (fields.length === 2) window.gatebotPasswordFields(fields[0], fields[1]);
}
