#!/bin/zsh
# 可选清理：从 db.sqlite3 里删掉 Django 时代的系统表（auth_* / django_*）。
# 业务七张 chat_* 表不受影响。先做带时间戳的备份，再执行删除。
set -e
DB=${1:-db.sqlite3}
BAK="${DB}.bak-fastapi-$(date +%Y%m%d-%H%M%S)"
cp "$DB" "$BAK"
echo "已备份到 $BAK"
sqlite3 "$DB" <<'SQL'
DROP TABLE IF EXISTS auth_user_groups;
DROP TABLE IF EXISTS auth_user_user_permissions;
DROP TABLE IF EXISTS auth_group_permissions;
DROP TABLE IF EXISTS auth_permission;
DROP TABLE IF EXISTS auth_group;
DROP TABLE IF EXISTS auth_user;
DROP TABLE IF EXISTS django_admin_log;
DROP TABLE IF EXISTS django_content_type;
DROP TABLE IF EXISTS django_session;
DROP TABLE IF EXISTS django_migrations;
# sqlite_sequence 不删：它是 sqlite 自己的自增计数器（业务表主键用了 AUTOINCREMENT），
# 删了会让新行复用已删行的旧 id，ChatCompaction.covers_until 的 id 比较可能错乱
VACUUM;
SQL
echo "Django 系统表已删除（业务表 chat_* 未动）"
sqlite3 "$DB" ".tables"
