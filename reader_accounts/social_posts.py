"""Publicaciones literarias, feed e interacciones con permisos compartidos."""
import json
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import DatabaseError, connections, transaction
from django.db.models import Avg, Case, Count, Exists, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Collate, Replace, Upper
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from core.literary_identity import normalize_identity
from core.literary_search import _catalogue_isbn
from core.models import Libro

from .library import present_book
from .models import Follow, PostLike, SocialComment, SocialPost, SocialProfile, SocialReport
from .social_forms import CommentForm, PostForm, ReportForm
from .social_policy import action_limit, community, visible_comments, visible_post, visible_posts
from .social_profiles import profile_for
from .notifications import emit

COMMENTS_PER_PAGE = 15


def catalogue_book(book):
    card = present_book(SimpleNamespace(titulo=book.titulo, autores=book.autor.nombre,
        google_id=book.google_book_id or f'db_{book.pk}', imagen_url=book.portada_url))
    card.catalogue_id = book.pk
    card.year = book.fecha_publicacion.year if book.fecha_publicacion else None
    return card


def posts_page(request, queryset, number, size=10):
    comment_visibility = Q(comments__author__published=True, comments__author__user__is_active=True)
    if request.user.is_authenticated:
        comment_visibility |= Q(comments__author__user=request.user)
    queryset = queryset.select_related('author').annotate(
        like_count=Count('likes', distinct=True),
        comment_count=Count('comments', filter=Q(comments__moderated=False) & comment_visibility, distinct=True),
    )
    if request.user.is_authenticated:
        queryset = queryset.annotate(viewer_likes=Exists(
            PostLike.objects.filter(author__user=request.user, post_id=OuterRef('pk'))))
    page = Paginator(queryset.order_by('-created_at', '-pk'), size).get_page(number)
    page.object_list = list(page.object_list)
    ids = {post.catalogue_id for post in page if post.catalogue_id}
    books = Libro.objects.select_related('autor').in_bulk(ids) if ids else {}
    for post in page:
        post.linked_book = catalogue_book(books[post.catalogue_id]) if post.catalogue_id in books else None
        post.can_link_author = post.author.published
        post.was_edited = (post.edited_at - post.created_at).total_seconds() >= 1
    return page


def owned_post(request, pk):
    return get_object_or_404(SocialPost.objects.select_related('author'), pk=pk, author__user=request.user)


@community
@require_safe
def feed(request):
    scope = 'seguidos' if request.GET.get('ver') == 'seguidos' and request.user.is_authenticated else 'recientes'
    posts = visible_posts(request.user).filter(is_review=True, author__published=True, author__user__is_active=True)
    if scope == 'seguidos':
        following = Follow.objects.filter(follower__user=request.user, follower__published=True).values('target_id')
        posts = posts.filter(author_id__in=following).exclude(visibility=SocialPost.Visibility.PRIVATE)
    else:
        posts = posts.filter(visibility=SocialPost.Visibility.PUBLIC)
    page = posts_page(request, posts, request.GET.get('page'))
    template = 'accounts/social/feed_entries.html' if request.GET.get('fragment') == '1' else 'accounts/social/feed.html'
    return render(request, template, {'feed_scope': scope, 'posts': page})


@community
@require_safe
def book(request, pk):
    if not 0 < pk <= 2**63-1:
        raise Http404
    found = get_object_or_404(Libro.objects.select_related('autor'), pk=pk)
    public_reviews = visible_posts(request.user).filter(
        catalogue_id=found.pk, is_review=True, visibility=SocialPost.Visibility.PUBLIC,
        author__published=True, author__user__is_active=True,
    )
    from core.books_google import source_synopsis, synopsis_provenance
    ratings = public_reviews.aggregate(review_average=Avg('rating'), review_total=Count('rating'))
    return render(request, 'accounts/social/book.html', {
        'book': catalogue_book(found), 'synopsis': source_synopsis({'synopsis': found.sinopsis}),
        'synopsis_source': synopsis_provenance(found.sinopsis),
        'posts': posts_page(request, public_reviews, request.GET.get('page')),
        **ratings,
    })


def search_books(term):
    """Búsqueda por identidad, con el ID de la edición elegida intacto."""
    books = Libro.objects.select_related('autor')
    if not 2 <= len(term) <= 80:
        return books.none()
    isbn = _catalogue_isbn(term)
    if isbn:
        # Las ediciones de volcados anteriores pueden conservar guiones.
        fields = ('isbn_10', 'isbn_13')
        books = books.alias(**{f'lookup_{field}': Upper(
            Replace(Replace(field, Value('-'), Value('')), Value(' '), Value('')))
            for field in fields})
        return books.filter(Q(lookup_isbn_10=isbn) | Q(lookup_isbn_13=isbn)).order_by('pk')
    # No mezclar materias ni sinopsis en un selector de identidades.
    # Los tokens admiten autores con apellidos invertidos e iniciales.
    tokens = list(dict.fromkeys(re.findall(r'[^\W_]+', term.casefold())))[:10]
    if not tokens or not any(len(token) >= 2 for token in tokens):
        return books.none()
    title, author = 'titulo', 'autor__nombre'
    if connections[books.db].vendor == 'mysql':
        collation = 'utf8mb4_0900_ai_ci'
        books = books.alias(lookup_title=Collate(title, collation), lookup_author=Collate(author, collation))
        title, author = 'lookup_title', 'lookup_author'

    def match(field, lookup, value):
        return Q(**{f'{field}__{lookup}': value})

    condition = Q()
    rank = Value(0)
    for token in tokens:
        condition &= match(title, 'icontains', token) | match(author, 'icontains', token)
        rank += Case(When(match(title, 'icontains', token), then=Value(4)),
                     default=Value(0), output_field=IntegerField())
    rank += Case(When(match(title, 'iexact', term), then=Value(40)),
                 When(match(author, 'iexact', term), then=Value(24)),
                 When(match(title, 'icontains', term), then=Value(16)),
                 When(match(author, 'icontains', term), then=Value(12)),
                 default=Value(0), output_field=IntegerField())
    # Los alias revisados sólo apuntan a la combinación título / autor.
    key = normalize_identity(term)
    from core.mysql_retrieval import catalogue_ids_for_alias
    if catalogue_ids := catalogue_ids_for_alias(term):
        condition |= Q(pk__in=catalogue_ids)
        rank += Case(When(pk__in=catalogue_ids, then=Value(24)),
                     default=Value(0), output_field=IntegerField())
    for names, byline in search_aliases(key):
        if any(key in normalize_identity(name) for name in names):
            variants = Q()
            for name in names:
                variants |= match(title, 'iexact', name)
            related = variants & match(author, 'iexact', byline)
            condition |= related
            rank += Case(When(related, then=Value(18)), default=Value(0), output_field=IntegerField())
    return books.filter(condition).alias(lookup_rank=rank).order_by('-lookup_rank', 'titulo', 'pk')


def search_aliases(key):
    """Lee sólo variantes bibliográficas revisadas y conserva la autoría."""
    from core.literary_library import _curated_alias_entries
    from core.mysql_public_memory import database_alias
    from core.literary_identity import confirmed_aliases

    for entry in _curated_alias_entries():
        yield [entry['title'], *(alias['title'] for alias in entry['aliases'])], entry['author']
    alias = database_alias()
    if not alias or len(key) < 4:
        return
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("""SELECT w.record FROM mem_memory_works w JOIN (
                SELECT DISTINCT work_id FROM mem_memory_aliases
                WHERE title_key LIKE %s ORDER BY work_id LIMIT 50
            ) selected ON selected.work_id=w.work_id""", ('%' + key + '%',))
            rows = cursor.fetchall()
    except DatabaseError:
        return  # La disponibilidad del índice auxiliar no bloquea el catálogo.
    for (raw,) in rows:
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict) or not record.get('title') or not record.get('author'):
            continue
        variants = confirmed_aliases(record)
        if variants:
            yield [record['title'], *(item['title'] for item in variants)], record['author']


def search_page(request):
    term = request.GET.get('q', '').strip()[:80]
    page = Paginator(search_books(term), 10).get_page(request.GET.get('pagina'))
    page.object_list = [catalogue_book(book) for book in page.object_list]
    return {'search_term': term, 'search_books': page}


@community
@login_required
@action_limit('post', 12)
@require_http_methods(['GET', 'HEAD', 'POST'])
def post_editor(request, pk=None):
    entry = owned_post(request, pk) if pk else None
    profile = entry.author if entry else (
        SocialProfile.objects.filter(user=request.user).first() or SocialProfile(user=request.user))
    initial = {'submission_id': uuid4(), 'allow_comments': True} if entry is None else {}
    if request.method != 'POST':
        selected = request.GET.get('libro', '')
        if selected.isascii() and selected.isdecimal() and len(selected) <= 19:
            if 0 < int(selected) <= 2**63 - 1:
                initial['catalogue_id'] = int(selected)
        elif selected == 'ninguno':
            initial['catalogue_id'] = None
    form = PostForm(request.POST if request.method == 'POST' else None, instance=entry, profile=profile,
                    initial=initial, editing=bool(entry))
    if request.method != 'POST' and request.GET.get('fragment') == '1':
        return render(request, 'accounts/social/review_search.html', search_page(request))
    status = 400 if form.is_bound else 200
    if request.method == 'POST':
        try:
            if form.is_valid():
                with transaction.atomic(using='accounts'):
                    profile = profile_for(request.user)
                    profile = SocialProfile.objects.select_for_update().get(pk=profile.pk)
                    fields = {name: form.cleaned_data[name] for name in PostForm.Meta.fields}
                    fields['is_review'] = True
                    if not profile.published and fields['visibility'] != SocialPost.Visibility.PRIVATE:
                        form.add_error('visibility', 'Tu perfil es privado. Puedes guardar la reseña como privada.')
                    elif entry:
                        saved = get_object_or_404(SocialPost.objects.select_for_update(),
                                                 pk=entry.pk, author=profile)
                        for key, value in fields.items():
                            setattr(saved, key, value)
                        saved.save(update_fields=[*fields, 'edited_at'])
                    else:
                        saved, created = SocialPost.objects.get_or_create(
                            author=profile, submission_id=form.cleaned_data['submission_id'], defaults=fields)
                        if created:
                            emit(profile.user_id, 'review', f'review:{saved.pk}', saved.pk)
                if not form.errors:
                    if saved.moderated:
                        messages.info(request, 'Guardamos tu reseña. Permanece oculta por moderación.')
                        return redirect('perfil')
                    notices = {
                        SocialPost.Visibility.PRIVATE: 'Reseña privada guardada. Solo tú puedes verla.',
                        SocialPost.Visibility.FOLLOWERS: 'Reseña compartida con tus seguidores.',
                        SocialPost.Visibility.PUBLIC: 'Reseña publicada en Recientes.',
                    }
                    messages.success(request, notices[saved.visibility])
                    return redirect('social_post', pk=saved.pk)
        except DatabaseError:
            form.add_error(None, 'No pudimos guardar tu reseña. Conservamos tu texto para que puedas reintentar.')
            status = 503
    selection = form.selected_book
    if not form.is_bound:
        selected_id = form.initial.get('catalogue_id')
        if selected_id:
            selection = Libro.objects.select_related('autor').filter(pk=selected_id).first()
    search = (search_page(request) if not form.is_bound
              else {'search_term': request.GET.get('q', '').strip()[:80]})
    return render(request, 'accounts/social/post_editor.html', {
        'form': form, 'entry': entry, 'selected': catalogue_book(selection) if selection else None,
        'profile_is_public': profile.published, **search,
    }, status=status)


@community
@login_required
@require_POST
@action_limit('post', 12)
def delete_post(request, pk):
    post = owned_post(request, pk)
    if request.POST.get('confirm') != 'yes':
        return HttpResponseBadRequest('Confirma la eliminación de la publicación.')
    post.delete()
    messages.success(request, 'Eliminamos la publicación.')
    return redirect('perfil')


def post_response(request, post, *, form=None, status=200):
    page = posts_page(request, visible_posts(request.user).filter(pk=post.pk), 1)
    if not page:
        raise Http404
    post = page[0]
    comments = visible_comments(post, request.user) if post.allow_comments else SocialComment.objects.none()
    number = request.GET.get('page')
    comment_id = request.GET.get('comentario', '')
    if comment_id:
        try:
            target = comments.filter(pk=UUID(comment_id)).first()
        except ValueError:
            target = None
        if target:
            earlier = comments.filter(Q(created_at__lt=target.created_at) |
                Q(created_at=target.created_at, pk__lt=target.pk)).count()
            number = earlier // COMMENTS_PER_PAGE + 1
    return render(request, 'accounts/social/post.html', {
        'entry': post, 'comments': Paginator(comments, COMMENTS_PER_PAGE).get_page(number),
        'comment_form': form or CommentForm(initial={'submission_id': uuid4()}),
        'report_form': ReportForm(),
    }, status=status)


@community
@require_safe
def post_detail(request, pk):
    return post_response(request, visible_post(request.user, pk))


def published_actor(request):
    profile = SocialProfile.objects.filter(user=request.user, published=True).first()
    if not profile:
        messages.error(request, 'Habilita tu perfil público para interactuar con otros lectores.')
    return profile


@community
@login_required
@require_POST
@action_limit('like', 36)
def like_post(request, pk):
    post = visible_post(request.user, pk)
    if post.visibility == SocialPost.Visibility.PRIVATE:
        raise Http404
    action = request.POST.get('action')
    if action == 'remove':
        PostLike.objects.filter(author__user=request.user, post=post).delete()
    elif action == 'add':
        actor = published_actor(request)
        if actor:
            with transaction.atomic(using='accounts'):
                _, created = PostLike.objects.get_or_create(author=actor, post=post)
                if created:
                    emit(post.author.user_id, 'like', f'like:{post.pk}:{actor.pk}',
                         post.pk, actor_id=actor.user_id)
    else:
        return HttpResponseBadRequest('Acción inválida.')
    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({'liked': PostLike.objects.filter(author__user=request.user, post=post).exists(),
                             'count': post.likes.count()})
    return redirect('social_post', pk=pk)


@community
@login_required
@require_POST
@action_limit('comment', 10)
def comment_post(request, pk):
    post = visible_post(request.user, pk)
    if not post.allow_comments or post.visibility == SocialPost.Visibility.PRIVATE:
        raise Http404
    actor = published_actor(request)
    if actor is None:
        return redirect('social_post', pk=pk)
    form = CommentForm(request.POST)
    if not form.is_valid():
        return post_response(request, post, form=form, status=400)
    reply_to = form.cleaned_data.get('reply_to')
    parent = visible_comments(post, request.user).filter(pk=reply_to).first() if reply_to else None
    if reply_to and parent is None:
        form.add_error('reply_to', 'El comentario original ya no está disponible.')
        return post_response(request, post, form=form, status=400)
    with transaction.atomic(using='accounts'):
        body = form.cleaned_data['body']
        comment, created = SocialComment.objects.get_or_create(
            post=post, author=actor, submission_id=form.cleaned_data['submission_id'], defaults={'body': body})
        if created:
            recipients = {post.author.user_id: 'comment'}
            if parent:
                recipients[parent.author.user_id] = 'reply'
            aliases = set(re.findall(r'(?<![\w@])@([a-z0-9][a-z0-9_.-]{2,31})(?![\w.-])', body.lower()))
            if aliases:
                for user in SocialProfile.objects.filter(published=True, alias__in=aliases).select_related('user'):
                    if user.user_id not in recipients and visible_posts(user.user).filter(pk=post.pk).exists():
                        recipients[user.user_id] = 'mention'
            for recipient_id, kind in recipients.items():
                emit(recipient_id, kind, f'comment:{comment.pk}', post.pk, actor_id=actor.user_id)
    return redirect('social_post', pk=pk)


@community
@login_required
@require_POST
@action_limit('comment', 10)
def delete_comment(request, pk, comment_id):
    post = visible_post(request.user, pk)
    if request.POST.get('confirm') != 'yes':
        return HttpResponseBadRequest('Confirma la eliminación del comentario.')
    comments = SocialComment.objects.filter(post=post)
    if post.author.user_id != request.user.pk:
        comments = comments.filter(author__user=request.user)
    get_object_or_404(comments, pk=comment_id).delete()
    return redirect('social_post', pk=pk)


@community
@login_required
@require_POST
@action_limit('report', 6)
def report_content(request, pk, comment_id=None):
    post = visible_post(request.user, pk)
    if post.visibility == SocialPost.Visibility.PRIVATE:
        raise Http404
    if comment_id:
        if not post.allow_comments:
            raise Http404
        comment = get_object_or_404(visible_comments(post, request.user), pk=comment_id)
        target = {'comment': comment}
        author_id = comment.author.user_id
    else:
        target = {'post': post}
        author_id = post.author.user_id
    if author_id == request.user.pk:
        return HttpResponseBadRequest('Puedes retirar tu propio contenido desde la publicación.')
    form = ReportForm(request.POST)
    if not form.is_valid():
        return render(request, 'accounts/social/report.html', {'entry': post, 'form': form}, status=400)
    SocialReport.objects.get_or_create(reporter=request.user, **target, defaults={'reason': form.cleaned_data['reason']})
    messages.success(request, 'El reporte quedó registrado para revisión.')
    return redirect('social_post', pk=pk)
