# 给会话加规划模式开关（auto/plan/off），见 chat/models.py::ChatSession.orchestration

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0010_agentrun'),
    ]

    operations = [
        migrations.AddField(
            model_name='chatsession',
            name='orchestration',
            field=models.CharField(choices=[('auto', '自动'), ('plan', '规划'), ('off', '普通')], default='auto', max_length=8),
        ),
    ]
