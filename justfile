# CareerBench Runner: local dev commands
#
# API and Swagger: http://127.0.0.1:1080/api/docs · Explorer: http://127.0.0.1:1080/
# Docs: http://127.0.0.1:1080/docs/ · Admin: /admin/ (staff login; `just admin <email> <password>`).

build ARGS='':
    docker compose build {{ARGS}}

up ARGS='':
    docker compose up {{ARGS}}

down:
    docker compose down

logs ARGS='':
    docker compose logs -f {{ARGS}}

migrate:
    docker compose exec api python manage.py migrate

makemigrations APP='':
    docker compose exec api python manage.py makemigrations {{APP}}

shell:
    docker compose exec api python manage.py shell

bash SERVICE='api':
    docker compose exec {{SERVICE}} bash

# Which queues each running worker consumes (Celery inspect).
workers:
    docker compose exec api celery -A careerbench_runner inspect active_queues

# Load the bench content (personas, goals, evals) from a checkout mounted at /eval-persona-goal-content.
load-content path='/eval-persona-goal-content':
    docker compose exec api python manage.py load_content {{path}}

# Seed the Explorer with demo runs, conversations and eval results (no advisor or LLM calls).
load-fixtures:
    docker compose exec api python manage.py loaddata explorer_demo

# Full-access key for Swagger and scripts (the Explorer needs none); add --read-only for a GET-only key.
# Prints the key once, plus an `export RUNNER_API_KEY='...'` line to paste into the terminal you curl from.
# Example: just apikey-create dashboards --read-only
apikey-create name *ARGS:
    docker compose exec api python manage.py create_api_key {{name}} {{ARGS}}

# Markdown eval report. Examples: just eval-report · just eval-report --run 2 --run 3
eval-report *ARGS:
    docker compose exec api python manage.py generate_eval_report {{ARGS}}

# Create a superuser non-interactively; the email is the login.
admin email password:
    docker compose exec -e DJANGO_SUPERUSER_EMAIL='{{email}}' -e DJANGO_SUPERUSER_PASSWORD='{{password}}' api python manage.py createsuperuser --no-input

# Run the test suite inside the api container. Example: just test careerbench_runner.explorer
test *ARGS='src':
    docker compose exec api python manage.py test {{ARGS}}

collectstatic:
    docker compose exec api python manage.py collectstatic --no-input

# Regenerate the configuration reference after editing conf.py.
config-reference:
    docker compose exec -T api python manage.py config_reference > docs/operations/configuration.md
