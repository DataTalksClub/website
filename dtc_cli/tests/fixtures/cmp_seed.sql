-- Synthetic CMP rows for the erasure integration test. Reserved domains only.
INSERT INTO accounts_customuser (id, password, is_superuser, username, first_name, last_name, email, is_staff, is_active, date_joined, role, dark_mode, country, region, registration_role, preferred_timezone)
VALUES (1, '!', false, 'subject', 'Sub', 'Ject', 'Subject@Example.TEST', false, true, now(), 'student', false, '', '', '', ''),
       (2, '!', false, 'other', 'Oth', 'Er', 'other@example.test', false, true, now(), 'student', false, '', '', '', ''),
       (3, '!', false, 'jim', 'Jim', 'Bob', 'jimsubject@example.test', false, true, now(), 'student', false, '', '', '', '');
INSERT INTO account_emailaddress (id, email, verified, "primary", user_id) VALUES (1, 'subject@example.test', true, true, 1), (2, 'other@example.test', true, true, 2);
INSERT INTO socialaccount_socialaccount (id, provider, uid, last_login, date_joined, extra_data, user_id) VALUES (1, 'github', '111', now(), now(), '{"email": "subject@example.test"}', 1);
INSERT INTO accounts_token (key, user_id) VALUES ('tok1', 1);
INSERT INTO courses_course (id, slug, title, description, social_media_hashtag, faq_document_url, first_homework_scored, finished, homework_problems_comments_field, project_passing_score, min_projects_to_pass, visible, registration_url, github_repo_url, requires_registration_approval, live_session_schedule_details, live_session_schedule_url, support_channel_name, support_channel_url, support_email, leaderboard_cache_version)
VALUES (1, 'c', 'C', '', '', '', false, false, false, 0, 1, true, '', '', false, '', '', '', '', '', 0);
INSERT INTO courses_registrationcampaign (id, slug, title, edition_label, is_active, marketing_markdown, meta_description, hero_image_url, video_url, created_at, updated_at, exclude_from_suggestions)
VALUES (1, 'camp', 'Camp', '', true, '', '', '', '', now(), now(), false), (2, 'camp2', 'Camp2', '', true, '', '', '', '', now(), now(), false);
INSERT INTO courses_courseregistration (id, email, email_normalized, name, country, region, role, comment, accepted_newsletter, created_at, updated_at, course_id, user_id, campaign_id, company_name, experience, github_url, linkedin_url, prereq_cli, prereq_docker, prereq_http, prereq_python, status, why_join, accepted_nebius_sharing, years_experience, email_confirmation_resend_count, email_confirmed, source, ukraine_region, landing_referrer, utm_campaign, utm_content, utm_medium, utm_source, utm_term, referred_by_id)
SELECT v.id, v.email, lower(v.email), 'n', '', '', '', '', false, now(), now(), 1, v.uid, v.camp, '', '', '', '', false, false, false, false, 'approved', '', false, '', 0, true, '', '', '', '', '', '', '', '', v.ref
FROM (VALUES (1, 'Subject@example.test', 1, NULL::bigint, 1), (2, 'other@example.test', 2, 1, 1), (3, 'subject@example.test', NULL, NULL, 2)) v(id, email, uid, ref, camp);
INSERT INTO courses_referralreward (id, points, created_at, referred_id, referrer_id) VALUES (1, 5, now(), 2, 1);
INSERT INTO courses_applicationnotification (id, idempotency_key, decision_sequence, template_key, recipient, context, status, attempt_count, next_attempt_at, last_error, relay_message_id, created_at, updated_at, registration_id)
VALUES (1, gen_random_uuid(), 1, 't', 'subject@example.test', '{"applicant_email": "subject@example.test"}', 'sent', 1, now(), '', '', now(), now(), 1);
INSERT INTO courses_enrollment (id, enrollment_date, display_name, display_on_leaderboard, total_score, course_id, student_id, disable_learning_in_public, display_public_profile, bonus_points)
VALUES (1, now(), 'Subject', true, 0, 1, 1, false, false, 0), (2, now(), 'Other', true, 0, 1, 2, false, false, 0);
INSERT INTO courses_homework (id, slug, title, description, due_date, learning_in_public_cap, homework_url_field, time_spent_lectures_field, time_spent_homework_field, faq_contribution_field, course_id, state)
VALUES (1, 'hw', 'HW', '', now(), 0, false, false, false, false, 1, 'OP');
INSERT INTO courses_question (id, text, question_type, scores_for_correct_answer, homework_id) VALUES (1, 'q', 'MC', 1, 1);
INSERT INTO courses_submission (id, problems_comments, faq_contribution, submitted_at, questions_score, faq_score, learning_in_public_score, total_score, enrollment_id, homework_id, student_id)
VALUES (1, '', '', now(), 0, 0, 0, 0, 1, 1, 1), (2, '', '', now(), 0, 0, 0, 0, 2, 1, 2);
INSERT INTO courses_answer (id, answer_text, is_correct, question_id, submission_id) VALUES (1, 'a', true, 1, 1), (2, 'b', true, 1, 2);
INSERT INTO courses_project (id, slug, title, description, submission_due_date, learning_in_public_cap_project, peer_review_due_date, time_spent_project_field, problems_comments_field, faq_contribution_field, learning_in_public_cap_review, number_of_peers_to_evaluate, time_spent_evaluation_field, state, course_id, points_for_peer_review)
VALUES (1, 'p', 'P', '', now(), 0, now(), false, false, false, 0, 1, false, 'OP', 1, 0);
INSERT INTO courses_projectsubmission (id, github_link, commit_id, faq_contribution, problems_comments, submitted_at, enrollment_id, project_id, student_id, passed, peer_review_learning_in_public_score, peer_review_score, project_faq_score, project_learning_in_public_score, project_score, reviewed_enough_peers, total_score, volunteer_review_only, invalid_repository_flagged)
VALUES (1, 'g', 'c', '', '', now(), 1, 1, 1, false, 0, 0, 0, 0, 0, false, 0, false, false), (2, 'g', 'c', '', '', now(), 2, 1, 2, false, 0, 0, 0, 0, 0, false, 0, false, false);
INSERT INTO courses_reviewcriteria (id, description, options, review_criteria_type, course_id) VALUES (1, 'd', '[]', 'RB', 1);
INSERT INTO courses_peerreview (id, note_to_peer, problems_comments, reviewer_id, submission_under_evaluation_id, optional, state) VALUES (1, '', '', 1, 2, false, 'SU'), (2, '', '', 2, 2, false, 'SU');
INSERT INTO courses_criteriaresponse (id, answer, criteria_id, review_id) VALUES (1, '1', 1, 1), (2, '1', 1, 2);
INSERT INTO courses_projectevaluationscore (id, score, review_criteria_id, submission_id) VALUES (1, 1, 1, 1);
INSERT INTO courses_projectvote (id, created_at, submission_id, voter_id) VALUES (1, now(), 2, 1);
INSERT INTO courses_leaderboardcomplaint (id, issue_type, description, resolved, created_at, enrollment_id, reporter_id) VALUES (1, 'r', '', false, now(), 2, 1);
INSERT INTO courses_wrappedstatistics (id, year, is_visible, total_participants, total_enrollments, total_hours, total_certificates, total_points, course_stats, leaderboard, calculated_at, created_at)
VALUES (1, 2025, true, 2, 2, 0, 0, 0, '{}', '[{"rank": 1, "student_id": 1, "display_name": "Subject", "total_score": 9}, {"rank": 2, "student_id": 2, "display_name": "Other", "total_score": 5}]', now(), now());
INSERT INTO courses_userwrappedstatistics (id, total_points, total_hours, homework_count, project_count, peer_reviews_given, learning_in_public_count, faq_contributions_count, certificates_earned, courses, display_name, calculated_at, user_id, wrapped_id)
VALUES (1, 0, 0, 0, 0, 0, 0, 0, 0, '[]', 'Subject', now(), 1, 1);
INSERT INTO data_datamailercontactevent (id, event_id, event_type, email, audience, client, preference_key, payload, created_at, duplicate_count)
VALUES (1, 'e1', 'subscribed', 'SUBJECT@example.test', 'a', 'c', '', '{}', now(), 0), (2, 'e2', 'subscribed', 'other@example.test', 'a', 'c', '', '{}', now(), 0);
INSERT INTO data_datamaileroutboxevent (id, event_id, event_type, idempotency_key, ordering_key, status, payload, attempt_count, max_attempts, next_attempt_at, last_error, response_payload, occurred_at, created_at, updated_at)
VALUES (1, 'o1', 'member', 'k1', 'k1', 'acked', '{"member_payload": {"email": "subject@example.test"}}', 1, 5, now(), '', '{}', now(), now(), now()),
       (2, 'o2', 'member', 'k2', 'k2', 'acked', '{"user_id": 1}', 1, 5, now(), '', '{}', now(), now(), now()),
       (3, 'o3', 'send', 'k3', 'k3', 'acked', '{"label": "x"}', 1, 5, now(), '', '{"recipient_list": ["other@example.test", "subject@example.test", "xsubject@example.test", "subject@example.test.au"]}', now(), now(), now());
INSERT INTO data_datamailersendaudit (id, send_type, status, idempotency_key, template_key, category_tag, list_key, source, event, intended_count, created_count, enqueued_count, skipped_count, idempotent_replay_count, error, response_payload, occurred_at, created_at, updated_at)
VALUES (1, 's', 'ok', 'i', 't', '', '', '', '', 2, 2, 2, 0, 0, 'failed for subject@example.test,subject@example.test', '{"recipient_list": ["subject@example.test", "other@example.test"]}', now(), now(), now());
INSERT INTO django_session (session_key, session_data, expire_date) VALUES
  ('sessionsubject1', '.eJyrVopPLC3JiC8tTi2Kz0xRslIyVNJBFstILM4AilYQCZRqAQuKISc:1abcde:signature', now()),
  ('sessionsubject2', 'eyJfYXV0aF91c2VyX2lkIjoiMSJ9:1abcde:signature', now()),
  ('sessionsubject3', 'aGFzaDp7Il9hdXRoX3VzZXJfaWQiOiAiMSJ9', now()),
  ('sessionother0001', '.eJyrVopPLC3JiC8tTi2Kz0xRslIyUtJBFstILM4AilYSCZRqAQ9OIVA:1abcde:signature', now());
