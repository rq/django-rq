from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('django_rq', '0003_alter_dashboard_permission_names')]

    operations = [
        migrations.AlterModelOptions(
            name='dashboard',
            options={
                'base_manager_name': 'objects',
                'default_permissions': (),
                'managed': False,
                'permissions': (('admin', 'Access admin page'),),
                'verbose_name': 'Django-RQ',
                'verbose_name_plural': 'Django-RQ',
            },
        ),
    ]
