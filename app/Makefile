COMPOSE := docker compose

.PHONY: help up down logs ps rebuild test shell migrate check reset

help:
	@echo "make up        build and start the stack"
	@echo "make down      stop the stack (keeps the database volume)"
	@echo "make logs      follow all logs"
	@echo "make ps        show container health"
	@echo "make rebuild   rebuild images and recreate containers"
	@echo "make test      run the Django test suite inside the web container"
	@echo "make shell     open a shell in the web container"
	@echo "make migrate   apply migrations"
	@echo "make check     run Django's system checks"
	@echo "make reset     stop everything and delete the database volume"

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps

rebuild:
	$(COMPOSE) up -d --build --force-recreate

test:
	$(COMPOSE) exec web python manage.py test --verbosity 2

shell:
	$(COMPOSE) exec web sh

migrate:
	$(COMPOSE) exec web python manage.py migrate

check:
	$(COMPOSE) exec web python manage.py check

reset:
	$(COMPOSE) down -v
