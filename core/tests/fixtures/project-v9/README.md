# Format v9 project (migration test)

Synthetic format v9 fixture (before clip timeline items): two 48×96 cuts, a chosen
`generate.fake-blend` still and a `motion.fake-fixed-size` clip (64×40, 8 frames at 8 fps)
in their gap, a built timeline (which v9 plays without the clip), and an author edit on
`c001` (motion `zoom_out`, focus 0.4, 0.3). Used by `core/tests/test_timeline_clips.py`;
copy it before opening, because opening and building save the project.
