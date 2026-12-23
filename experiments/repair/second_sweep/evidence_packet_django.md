# Django 3.2→4.2 evidence packet v0.1.0

**Status: draft, waiting for the operator's approval. No model has seen it.** Written by [build_packet.py](build_packet.py)
by the rule in [protocol §24](../../protocol.md), before any client code was read; do not edit it by hand. The runner
appends [rule_schema_v4.json](../../rule_schema_v4.json).

Everything between the two horizontal rules is the literal packet content.

---

## Task

Produce **one JSON migration rule bundle** for the following frozen task. An engine applies it to many repositories.

### Dependency change

- Library: Django
- Old version: 3.2 (verified against 3.2.25)
- New (target) version: 4.2 (verified against 4.2.16)
- Source: the Django release notes, https://docs.djangoproject.com/en/4.2/releases/

### In-scope edit sites

Python code that worked on Django 3.2 and fails on 4.2 because of a removal or change listed below. An error from
Django's own system check is a failure too. The code must keep the behaviour it had on 3.2. Cover every listed item
that can occur in a project's Python code and that the rule language can fix. All Python files except tests are read,
including generated ones such as migrations.

### Sites that need a person

If the right replacement depends on a decision the code does not show, abstain on the call.

### Out of scope

- Anything the sections below do not list, including features that are only deprecated in 4.2.
- Templates, settings values, SQL, shell commands and documentation.

## What the release notes list as removed

Complete sections, unchanged, from the source of the notes (reStructuredText). The notes of 4.2 have no such section.

````text
Features removed in 4.0
=======================

These features have reached the end of their deprecation cycle and are removed
in Django 4.0.

See :ref:`deprecated-features-3.0` for details on these changes, including how
to remove usage of these features.

* ``django.utils.http.urlquote()``, ``urlquote_plus()``, ``urlunquote()``, and
  ``urlunquote_plus()`` are removed.

* ``django.utils.encoding.force_text()`` and ``smart_text()`` are removed.

* ``django.utils.translation.ugettext()``, ``ugettext_lazy()``,
  ``ugettext_noop()``, ``ungettext()``, and ``ungettext_lazy()`` are removed.

* ``django.views.i18n.set_language()`` doesn't set the user language in
  ``request.session`` (key ``_language``).

* ``alias=None`` is required in the signature of
  ``django.db.models.Expression.get_group_by_cols()`` subclasses.

* ``django.utils.text.unescape_entities()`` is removed.

* ``django.utils.http.is_safe_url()`` is removed.

See :ref:`deprecated-features-3.1` for details on these changes, including how
to remove usage of these features.

* The ``PASSWORD_RESET_TIMEOUT_DAYS`` setting is removed.

* The :lookup:`isnull` lookup no longer allows using non-boolean values as the
  right-hand side.

* The ``django.db.models.query_utils.InvalidQuery`` exception class is removed.

* The ``django-admin.py`` entry point is removed.

* The ``HttpRequest.is_ajax()`` method is removed.

* Support for the pre-Django 3.1 encoding format of cookies values used by
  ``django.contrib.messages.storage.cookie.CookieStorage`` is removed.

* Support for the pre-Django 3.1 password reset tokens in the admin site (that
  use the SHA-1 hashing algorithm) is removed.

* Support for the pre-Django 3.1 encoding format of sessions is removed.

* Support for the pre-Django 3.1 ``django.core.signing.Signer`` signatures
  (encoded with the SHA-1 algorithm) is removed.

* Support for the pre-Django 3.1 ``django.core.signing.dumps()`` signatures
  (encoded with the SHA-1 algorithm) in ``django.core.signing.loads()`` is
  removed.

* Support for the pre-Django 3.1 user sessions (that use the SHA-1 algorithm)
  is removed.

* The ``get_response`` argument for
  ``django.utils.deprecation.MiddlewareMixin.__init__()`` is required and
  doesn't accept ``None``.

* The ``providing_args`` argument for ``django.dispatch.Signal`` is removed.

* The ``length`` argument for ``django.utils.crypto.get_random_string()`` is
  required.

* The ``list`` message for ``ModelMultipleChoiceField`` is removed.

* Support for passing raw column aliases to ``QuerySet.order_by()`` is removed.

* The ``NullBooleanField`` model field is removed, except for support in
  historical migrations.

* ``django.conf.urls.url()`` is removed.

* The ``django.contrib.postgres.fields.JSONField`` model field is removed,
  except for support in historical migrations.

* ``django.contrib.postgres.fields.jsonb.KeyTransform`` and
  ``django.contrib.postgres.fields.jsonb.KeyTextTransform`` are removed.

* ``django.contrib.postgres.forms.JSONField`` is removed.

* The ``{% ifequal %}`` and ``{% ifnotequal %}`` template tags are removed.

* The ``DEFAULT_HASHING_ALGORITHM`` transitional setting is removed.
````

````text
Features removed in 4.1
=======================

These features have reached the end of their deprecation cycle and are removed
in Django 4.1.

See :ref:`deprecated-features-3.2` for details on these changes, including how
to remove usage of these features.

* Support for assigning objects which don't support creating deep copies with
  ``copy.deepcopy()`` to class attributes in ``TestCase.setUpTestData()`` is
  removed.

* Support for using a boolean value in
  :attr:`.BaseCommand.requires_system_checks` is removed.

* The ``whitelist`` argument and ``domain_whitelist`` attribute of
  ``django.core.validators.EmailValidator`` are removed.

* The ``default_app_config`` application configuration variable is removed.

* ``TransactionTestCase.assertQuerysetEqual()`` no longer calls ``repr()`` on a
  queryset when compared to string values.

* The ``django.core.cache.backends.memcached.MemcachedCache`` backend is
  removed.

* Support for the pre-Django 3.2 format of messages used by
  ``django.contrib.messages.storage.cookie.CookieStorage`` is removed.
````

## Signatures

Read from the two installed versions, for the callables that the sections name. `absent` means that the name does not
exist there. A name that still exists may behave differently. `<object object>` is an internal marker for an argument
that was not given; `get_random_string()` then returned 12 characters.

```text
django.utils.http.urlquote
    3.2.25: (url, safe='/')
    4.2.16: absent
django.utils.http.urlquote_plus
    3.2.25: (url, safe='')
    4.2.16: absent
django.utils.http.urlunquote
    3.2.25: (quoted_url)
    4.2.16: absent
django.utils.http.urlunquote_plus
    3.2.25: (quoted_url)
    4.2.16: absent
django.utils.encoding.force_text
    3.2.25: (s, encoding='utf-8', strings_only=False, errors='strict')
    4.2.16: absent
django.utils.encoding.smart_text
    3.2.25: (s, encoding='utf-8', strings_only=False, errors='strict')
    4.2.16: absent
django.utils.translation.ugettext
    3.2.25: (message)
    4.2.16: absent
django.utils.translation.ugettext_lazy
    3.2.25: (message)
    4.2.16: absent
django.utils.translation.ugettext_noop
    3.2.25: (message)
    4.2.16: absent
django.utils.translation.ungettext
    3.2.25: (singular, plural, number)
    4.2.16: absent
django.utils.translation.ungettext_lazy
    3.2.25: (singular, plural, number=None)
    4.2.16: absent
django.views.i18n.set_language
    3.2.25: (request)
    4.2.16: (request)
django.db.models.Expression.get_group_by_cols
    3.2.25: (self, alias=None)
    4.2.16: (self)
django.utils.text.unescape_entities
    3.2.25: (text)
    4.2.16: absent
django.utils.http.is_safe_url
    3.2.25: (url, allowed_hosts, require_https=False)
    4.2.16: absent
django.db.models.query_utils.InvalidQuery
    3.2.25: no signature
    4.2.16: absent
django.http.HttpRequest.is_ajax
    3.2.25: (self)
    4.2.16: absent
django.contrib.messages.storage.cookie.CookieStorage
    3.2.25: (*args, **kwargs)
    4.2.16: (*args, **kwargs)
django.core.signing.Signer
    3.2.25: (key=None, sep=':', salt=None, algorithm=None)
    4.2.16: (*args, key=None, sep=':', salt=None, algorithm=None, fallback_keys=None)
django.core.signing.dumps
    3.2.25: (obj, key=None, salt='django.core.signing', serializer=<class 'django.core.signing.JSONSerializer'>, compress=False)
    4.2.16: (obj, key=None, salt='django.core.signing', serializer=<class 'django.core.signing.JSONSerializer'>, compress=False)
django.core.signing.loads
    3.2.25: (s, key=None, salt='django.core.signing', serializer=<class 'django.core.signing.JSONSerializer'>, max_age=None)
    4.2.16: (s, key=None, salt='django.core.signing', serializer=<class 'django.core.signing.JSONSerializer'>, max_age=None, fallback_keys=None)
django.utils.deprecation.MiddlewareMixin.__init__
    3.2.25: (self, get_response=None)
    4.2.16: (self, get_response)
django.dispatch.Signal
    3.2.25: (providing_args=None, use_caching=False)
    4.2.16: (use_caching=False)
django.utils.crypto.get_random_string
    3.2.25: (length=<object object>, allowed_chars='abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789')
    4.2.16: (length, allowed_chars='abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789')
django.forms.ModelMultipleChoiceField
    3.2.25: (queryset, **kwargs)
    4.2.16: (queryset, **kwargs)
django.db.models.QuerySet.order_by
    3.2.25: (self, *field_names)
    4.2.16: (self, *field_names)
django.db.models.NullBooleanField
    3.2.25: (*args, **kwargs)
    4.2.16: (*args, **kwargs)
django.conf.urls.url
    3.2.25: (regex, view, kwargs=None, name=None)
    4.2.16: absent
django.contrib.postgres.fields.JSONField
    3.2.25: (verbose_name=None, name=None, encoder=None, decoder=None, **kwargs)
    4.2.16: (verbose_name=None, name=None, encoder=None, decoder=None, **kwargs)
django.contrib.postgres.fields.jsonb.KeyTransform
    3.2.25: (*args, **kwargs)
    4.2.16: absent
django.contrib.postgres.fields.jsonb.KeyTextTransform
    3.2.25: (*args, **kwargs)
    4.2.16: absent
django.contrib.postgres.forms.JSONField
    3.2.25: (*args, **kwargs)
    4.2.16: absent
django.test.TestCase.setUpTestData
    3.2.25: ()
    4.2.16: ()
django.core.validators.EmailValidator
    3.2.25: (message=None, code=None, allowlist=None, *, whitelist=None)
    4.2.16: (message=None, code=None, allowlist=None)
django.test.TransactionTestCase.assertQuerysetEqual
    3.2.25: (self, qs, values, transform=None, ordered=True, msg=None)
    4.2.16: (self, *args, **kw)
django.core.cache.backends.memcached.MemcachedCache
    3.2.25: (server, params)
    4.2.16: absent
```

## Output format

Respond with **only** one JSON object that validates against the Molt rule schema `molt.rule.v4`
(the full JSON Schema is appended after this packet). The envelope for this task is fixed:

```json
{
  "schema_version": "molt.rule.v4",
  "bundle_id": "django-3-2-to-4-2",
  "bundle_version": "0.1.0",
  "applies_to": {"library": "Django", "import_module": "django",
                 "old_version_range": ">=3.2,<4.0", "new_version_range": ">=4.2,<5.0"},
  "operations": []
}
```

Fill `operations`, at most 32, using only the schema's primitives:

- `rename_symbol` changes the last component of a dotted name, in imports and in uses. The name stays in its module.
- `change_import` moves a name to `new_module` in `from ... import` statements, and renames it if `new_name` is given.
  `new_module` may be outside the library. Uses through the module, such as `module.name`, are flagged, not edited.
- `rename_argument`, `add_argument` and `remove_argument` change one keyword of every call to `target_call`.
  `add_argument` skips calls that already pass the argument. `remove_argument` drops only values without side effects.
- `replace_call` applies several keyword edits to one call, all or none. `trigger_keyword` selects the calls.
- `move_flag_into_dict` replaces a boolean argument, wherever it is passed, by an entry in a dict argument.
- `remove_result_method` drops a method call on a function's result.
- `abstain` marks calls for a person. `when_keyword_absent` limits it to calls without that argument.
- `positional_parameters` is the **old** signature's parameter order. The engine does not know signatures, so without
  it an argument passed by position is not seen. Only `rename_argument`, `add_argument`, `replace_call`,
  `move_flag_into_dict` and `abstain` accept it. If one of them lists it for a call, the others must list the same.
  `replace_call` may not list an argument that it renames or removes. `remove_argument` sees keywords only.
- Names are matched as the code imports them. If code can import a name from two modules, one operation covers only one
  of them.
- Operations run in order, each on the output of the one before. No operation may use a name that an earlier one has
  renamed or moved, and no operation may produce a name that an earlier one looks for.
- Where a name may be the target but an edit is unsafe or the name is ambiguous, the engine leaves the code alone and
  flags the site. Methods of objects whose type the file does not show are neither changed nor flagged.
- A flagged site is unfinished work, and a repository with one does not count as migrated, unless an `abstain`
  operation flagged it and a person really has to decide there.

Every operation needs a unique lowercase `id`. Values are typed literals such as
`{"type": "bool", "value": false}`, never code strings. `description` and `reason` are ignored by the engine.

---

**Packet ends above this line.** The packet's author chose Django after the PyJWT null and had written probe rules for
some of these removals ([django_probe.py](django_probe.py)). The task statement and language notes are theirs; they
name no Django API.

The quoted sections come from Django 4.2.16 (source release SHA-256 `6f1616c2786c408ce86ab7e10f792b8f15742f7b7b7460243929cb371e7f1dad`) under this licence:

```text
Copyright (c) Django Software Foundation and individual contributors.
All rights reserved.

Redistribution and use in source and binary forms, with or without modification,
are permitted provided that the following conditions are met:

    1. Redistributions of source code must retain the above copyright notice,
       this list of conditions and the following disclaimer.

    2. Redistributions in binary form must reproduce the above copyright
       notice, this list of conditions and the following disclaimer in the
       documentation and/or other materials provided with the distribution.

    3. Neither the name of Django nor the names of its contributors may be used
       to endorse or promote products derived from this software without
       specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR
ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
(INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON
ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```
