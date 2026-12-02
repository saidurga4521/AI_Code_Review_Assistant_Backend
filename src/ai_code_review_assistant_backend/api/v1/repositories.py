import os
import tempfile
from typing import List, Optional
from fastapi import APIRouter,BackgroundTasks,Depends,HTTPException,status
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.db.models import (
  Repository,
  IndexedChunk,
  PRReview,
  ReviewFinding,
  WriteAction,
  DeveloperFeedback,
  User,
)
from ai_code_review_assistant_backend.db.session import SessionLocal, get_db
from ai_code_review_assistant_backend.schemas.repository import RepositoryResponse,RepositoryCreate,ChunkResponse 
from ai_code_review_assistant_backend.services.indexing_service import index_repository_files

from ai_code_review_assistant_backend.schemas.rag import QuestionRequest,QuestionResponse
from ai_code_review_assistant_backend.services.rag_service import answer_codebase_question
from ai_code_review_assistant_backend.api.v1.auth import get_current_user, verify_repo_access
from ai_code_review_assistant_backend.services.github_app_service import download_repository_archive
from ai_code_review_assistant_backend.services.vector_store import save_chunk_embeddings

# create the router
router=APIRouter(prefix='/repositories',tags=['Repositories'])

#1.connect a new repository
@router.post('/',response_model=RepositoryResponse)
def create_repository(repo_in:RepositoryCreate,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  connect a new github repository to the assistant
  """
  existing_repo=db.query(Repository).filter(Repository.name == repo_in.name).first()

  if existing_repo:
    raise HTTPException(
      status_code=status.HTTP_400_BAD_REQUEST,
      detail=f"Repository with name {repo_in.name} already exists"
    )
  new_repo=Repository(
    name=repo_in.name,
    user_id=current_user.id,
    clone_url=repo_in.clone_url,
    default_branch=repo_in.default_branch,
    status="UNINDEXED"
  )

  db.add(new_repo)
  db.commit()
  db.refresh(new_repo) # Reads the row back, so new_repo.id and created_at are filled in
  return new_repo


#2.GET/repositories:List all repositories
@router.get('/',response_model=List[RepositoryResponse])
def list_all_repositories(db:Session=Depends(get_db),curr_user:User=Depends(get_current_user)):
  """
  Get All Connected Repositories owned by the current user(super users see all)
  """
  if curr_user.is_superuser:
    return db.query(Repository).all()
  # Only return repositories owned by the authenticated user
  return db.query(Repository).filter(Repository.user_id == curr_user.id).all()

#3.GET/repositories/{repo_id}:Get single repository using id
@router.get('/{repo_id}',response_model=RepositoryResponse)
def get_repository(repo_id:int,db:Session=Depends(get_db),curr_user:User=Depends(get_current_user)):
  """
  Get the repository using repo_id
  """
  return verify_repo_access(repo_id=repo_id, current_user=curr_user, db=db)

def _generate_embeddings_background(repo_id: int) -> None:
  db = SessionLocal()
  repo = None
  try:
    repo = db.query(Repository).filter(Repository.id == repo_id).first()
    save_chunk_embeddings(repo_id=repo_id, db=db)
    if repo:
      repo.status = "READY"
      db.commit()
  except Exception as exc:
    db.rollback()
    print(f"Background embedding failed for repo_id={repo_id}: {exc}")
    if repo:
      repo.status = "FAILED"
      db.commit()
  finally:
    db.close()


#4.POST/repositories/{repo_id}/index: Trigger indexing
@router.post('/{repo_id}/index')
def trigger_indexing(
  repo_id:int,
  background_tasks:BackgroundTasks,
  repo_path:Optional[str]=None,
  db:Session=Depends(get_db),
  current_user:User=Depends(get_current_user)
):
  """
  Trigger code indexing for a repository and store chunks + embeddings in PostgreSQL.
  If `repo_path` is omitted, downloads and indexes the repository directly from GitHub.
  """

  repo=verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

  try:
    if repo_path and repo_path.strip():
      clean_path = repo_path.strip()
      if not os.path.isdir(clean_path):
        raise HTTPException(
          status_code=status.HTTP_400_BAD_REQUEST,
          detail=f"Local path '{clean_path}' not found on server. Leave repo_path empty to index directly from GitHub."
        )
      chunks_count=index_repository_files(repo_id=repo.id,repo_path=clean_path,db=db)
    else:
      with tempfile.TemporaryDirectory() as tmpdir:
        extracted_path = download_repository_archive(repo=repo, target_dir=tmpdir)
        chunks_count=index_repository_files(repo_id=repo.id,repo_path=extracted_path,db=db)

    # Gemini Free Tier allows 100 embed requests/minute; pace larger repos in background
    if chunks_count > 80:
      repo.status = "INDEXING"
      db.commit()
      background_tasks.add_task(_generate_embeddings_background, repo_id=repo.id)
      return {
        'message':f'Extracted {chunks_count} chunks for {repo.name}. Generating embeddings in background...',
        'chunks_saved':chunks_count,
        'embeddings_saved':0,
        'status':'INDEXING'
      }

    embeddings_count=save_chunk_embeddings(repo_id=repo.id, db=db)

    return {
      'message':f'Successfully indexed repository {repo.name}',
      'chunks_saved':chunks_count,
      'embeddings_saved':embeddings_count,
      'status':repo.status
    }

  except HTTPException:
    raise
  except Exception as e:
    db.rollback()
    repo.status = "FAILED"
    db.commit()
    raise HTTPException(
      status_code=500,
      detail=f"Indexing failed {str(e)}"
    )

#5.GET/repositories/{repo_id}/chunks:View all chunks for a repo
@router.get('/{repo_id}/chunks',response_model=List[ChunkResponse])
def get_repository_chunk(repo_id:int,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Get all the chunks extracted from this repository
  """
  verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)
  chunks=db.query(IndexedChunk).filter(IndexedChunk.repo_id == repo_id).all()
  return chunks  


#6.Post/repositories/{repo_id}/ask
@router.post('/{repo_id}/ask',response_model=QuestionResponse)
def ask_codebase_question(repo_id:int,request:QuestionRequest,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Ask any technical question about a repository.
  Returns an answer strictly grounded in the codebase with file/line evidence
  """
  verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

  try:
    result=answer_codebase_question(query=request.query,repo_id=repo_id,db=db)
    return result
  except Exception as e:
       raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error generating answer: {str(e)}"
        )


#7.DELETE /repositories/{repo_id}
@router.delete('/{repo_id}', status_code=status.HTTP_200_OK)
def delete_repository(repo_id:int, db:Session=Depends(get_db), current_user:User=Depends(get_current_user)):
  """
  Delete a repository and all of its chunks, reviews, findings, actions, and feedback.
  """
  repo = verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

  review_ids = [r.id for r in db.query(PRReview.id).filter(PRReview.repo_id == repo.id).all()]
  if review_ids:
    finding_ids = [f.id for f in db.query(ReviewFinding.id).filter(ReviewFinding.review_id.in_(review_ids)).all()]
    if finding_ids:
      db.query(DeveloperFeedback).filter(DeveloperFeedback.finding_id.in_(finding_ids)).delete(synchronize_session=False)
      db.query(WriteAction).filter(WriteAction.finding_id.in_(finding_ids)).delete(synchronize_session=False)
    db.query(ReviewFinding).filter(ReviewFinding.review_id.in_(review_ids)).delete(synchronize_session=False)
    db.query(PRReview).filter(PRReview.id.in_(review_ids)).delete(synchronize_session=False)

  db.query(IndexedChunk).filter(IndexedChunk.repo_id == repo.id).delete(synchronize_session=False)
  db.delete(repo)
  db.commit()
  return {"status": "deleted", "repo_id": repo_id}

  