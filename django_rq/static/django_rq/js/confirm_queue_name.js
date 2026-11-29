/*
 * Type-to-confirm guard for destructive confirmation pages.
 *
 * Enhancement only: the submit button ships enabled, so a browser without JS
 * still submits and gets the server side check. Markup contract:
 *
 *   <input type="text" data-rq-confirm-value="the-expected-value">
 *   <input type="submit">   (anywhere in the same form)
 */
(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        var input = document.querySelector('input[data-rq-confirm-value]');
        if (!input || !input.form) {
            return;
        }

        var submit = input.form.querySelector('input[type="submit"]');
        if (!submit) {
            return;
        }

        function sync() {
            submit.disabled = input.value.trim() !== input.dataset.rqConfirmValue;
        }

        input.addEventListener('input', sync);
        sync();
    });
})();
